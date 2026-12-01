import asyncio
import io
import json
import tempfile
import unittest
from contextlib import ExitStack, chdir, redirect_stdout
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

import httpx

from narwhal.backends import EngineBackend
from narwhal.backends import load as load_backend
from narwhal.backends.vllm import NixlConnector, VllmDialect
from narwhal.config.model import SharedDeviceAllocation
from narwhal.diagnostics.check import engines as engine_gates
from narwhal.diagnostics.check import evidence, preflight, profiles, transfer
from narwhal.diagnostics.check.engines import (
    gate_contract,
    gate_model,
    gate_pace,
    gate_reach,
    gate_tokenize,
)
from narwhal.diagnostics.check.profiles import gate_profile, gate_slo
from narwhal.diagnostics.check.report import Report
from narwhal.diagnostics.check.transfer import gate_consume, gate_produce
from narwhal.engines.attestation import AttestationDocument, EngineIdentity, make_attestation
from narwhal.engines.client import EngineClient, EngineError
from narwhal.engines.stream import parse_event
from narwhal.engines.validation import pairs_of, validation_pairs
from narwhal.observability.tools import ToolActivity
from narwhal.profiling.calibration import CalibrationCheck
from narwhal.profiling.generation import GenerationEvidence, read_generation
from narwhal.profiling.probe.offline import merge_profiles
from narwhal.profiling.store import ProfileStore
from narwhal.types import Role
from tests.fixtures import HandoffClient, calibration_document, fleet, profile
from tests.wire import engine_transports, vllm_engine

UNCALIBRATED = (
    "first-token deadline has no calibration evidence; run narwhal-check "
    "--calibrate-first-token and set engine.first_token_calibration_path"
)


class PreflightTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = fleet(Path(folder.name))
        output = redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    async def test_colocated_kv_engines_warn_about_individual_restarts(self):
        self.assertEqual(await engine_gates.colocated_restart_risk(self.cfg), "")
        third = replace(self.cfg.engines[0], iid="e9")
        released: dict[int, bool] = {}

        def colocate(engines):
            for index, spec in enumerate(engines):
                released.setdefault(8300 + index, True)
                yield replace(
                    spec,
                    url=f"http://node-a.invalid:{8200 + index}",
                    attestation_url=f"http://node-a.invalid:{8300 + index}/v1/attestation",
                )

        def respond(request):
            return httpx.Response(
                200, json={"launch": {"peer_release": released[request.url.port]}}
            )

        def unreachable(request):
            raise httpx.ConnectError("refused", request=request)

        attested = httpx.MockTransport(respond)
        pair = list(colocate(self.cfg.engines))
        self.cfg.engines = pair
        released[8300] = False
        risk = await engine_gates.colocated_restart_risk(self.cfg, attested)
        self.assertIn("engines e3 share a host with a KV consumer without attested peer", risk)
        self.assertIn("e0, e3 share a host with a KV consumer that has no other producer", risk)
        self.assertIn("whole-wave restart", risk)
        released[8300] = True
        risk = await engine_gates.colocated_restart_risk(self.cfg, attested)
        self.assertNotIn("without attested peer release", risk)
        self.assertIn("e0, e3 share a host with a KV consumer that has no other producer", risk)
        self.cfg.engines = list(colocate([*pair, third]))
        self.assertEqual(await engine_gates.colocated_restart_risk(self.cfg, attested), "")
        released[8301] = False
        risk = await engine_gates.colocated_restart_risk(self.cfg, attested)
        self.assertIn("engines e0, e9 share a host with a KV consumer without attested peer", risk)
        released[8301] = True
        pinned = [replace(spec, pin=True) for spec in self.cfg.engines]
        pinned[2] = replace(pinned[2], role=Role.DECODE)
        self.cfg.engines = pinned
        risk = await engine_gates.colocated_restart_risk(self.cfg, attested)
        self.assertIn("engines e0 share a host with a KV consumer that has no other producer", risk)
        self.cfg.engines = list(colocate([*pair, third]))
        risk = await engine_gates.colocated_restart_risk(self.cfg, httpx.MockTransport(unreachable))
        self.assertIn("engines e0, e3, e9 share a host with a KV consumer without attested", risk)
        self.cfg.engine_restart_policy = "whole_wave"
        self.assertEqual(await engine_gates.colocated_restart_risk(self.cfg, attested), "")
        self.cfg.engine_restart_policy = "individual"
        released[8300] = False
        self.assertIn(
            "whole-wave restart", await engine_gates.colocated_restart_risk(self.cfg, attested)
        )
        self.cfg.backend, self.cfg.connector = "sglang", "mooncake"
        self.assertEqual(await engine_gates.colocated_restart_risk(self.cfg, attested), "")

    async def test_reach_and_tokenize_account_for_unreachable_engines(self):
        client = SimpleNamespace(
            healthy=AsyncMock(side_effect=[True, False]),
            token_count=AsyncMock(return_value=None),
            dialect=VllmDialect(),
        )
        report = Report()
        live = await gate_reach(self.cfg, client, report)
        self.assertEqual(live, {"e0"})
        self.assertEqual(len(report.failed), 1)
        await gate_tokenize(self.cfg, live, client, report)
        self.assertEqual(len(report.failed), 2)
        self.assertEqual(len(report.skipped), 1)
        self.assertEqual(client.token_count.await_count, 1)

    async def test_disabled_token_counting_skips_exact_count_gate(self):
        self.cfg.tokenize = False
        client = SimpleNamespace(token_count=AsyncMock())
        report = Report()
        await gate_tokenize(self.cfg, {"e0", "e3"}, client, report)
        self.assertEqual(report.failed, [])
        self.assertIn("engine.tokenize is disabled", report.skipped[0])
        client.token_count.assert_not_awaited()

    async def test_contract_marks_only_unsafe_engines(self):
        contract = self.cfg.engine_contract
        document = AttestationDocument(contract, dict.fromkeys(contract.fields(), "fixture"))

        def handle(request):
            if request.url.path == "/version":
                return httpx.Response(200, json={"version": contract.engine_version})
            if request.url.path == "/metrics":
                return httpx.Response(200, text="process_start_time_seconds 100\n")
            start = 101 if request.url.host == "engine-3.invalid" else 100
            return httpx.Response(
                200, json=make_attestation(document, EngineIdentity(contract.engine_version, start))
            )

        report = Report()
        unsafe = await gate_contract(
            self.cfg, {"e0", "e3"}, report, transport=httpx.MockTransport(handle)
        )
        self.assertEqual(unsafe, {"e3"})
        self.assertEqual(len(report.failed), 1)

    async def test_model_gate_rejects_wrong_missing_and_unreadable_model_ids(self):
        for response in (
            {"data": [{"id": "another-model"}]},
            {"data": []},
            {"data": [{}]},
            {"data": None},
            "malformed-json",
            httpx.ReadTimeout("model endpoint"),
        ):
            calls = []

            def handle(request, response=response, calls=calls):
                calls.append(request.url.path)
                if isinstance(response, Exception):
                    raise response
                if isinstance(response, str):
                    return httpx.Response(200, text=response)
                return httpx.Response(200, json=response)

            with self.subTest(response=response):
                report = Report()
                incompatible = await gate_model(
                    self.cfg, {"e0"}, report, transport=httpx.MockTransport(handle)
                )
                self.assertEqual(incompatible, {"e0"})
                self.assertEqual(len(report.failed), 1)
                self.assertEqual(report.skipped, ["e3 model: unreachable"])
                self.assertEqual(calls, ["/v1/models"])

    async def test_model_gate_accepts_a_served_alias(self):
        report = Report()
        incompatible = await gate_model(
            self.cfg,
            {"e0", "e3"},
            report,
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json={"data": [{"id": "alias"}, {"id": self.cfg.model}]}
                )
            ),
        )
        self.assertEqual(incompatible, set())
        self.assertEqual(report.failed, [])
        self.assertEqual(report.skipped, [])

    async def pace(self, durations, *, payload=None, store=None, live=None, repeats=2):
        ticks = iter(value for duration in durations for value in (0, duration))
        clock = SimpleNamespace(time=lambda: next(ticks))
        body = {"usage": {"prompt_tokens": 100}} if payload is None else payload
        report = Report()
        with patch.object(engine_gates, "asyncio", SimpleNamespace(get_event_loop=lambda: clock)):
            slow = await gate_pace(
                self.cfg,
                {spec.iid for spec in self.cfg.engines} if live is None else live,
                report,
                store=store,
                repeats=repeats,
                transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body)),
            )
        return slow, report

    async def test_pace_uses_the_fastest_repeat_and_an_inclusive_profile_limit(self):
        store = ProfileStore(self.cfg.profiles_path)
        for spec in self.cfg.engines:
            store.put(profile(spec.iid, ttft_a=0, ttft_b=0, ttft_c=1))
        slow, report = await self.pace([9, 1.5, 1.5001, 2], store=store)
        self.assertEqual(slow, {"e3"})
        self.assertEqual(len(report.failed), 1)
        self.assertIn("own profile", report.failed[0])
        self.assertEqual(report.skipped, [])

    async def test_pace_repeats_cannot_reuse_a_cached_prefix(self):
        bodies = []

        def answer(request):
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"usage": {"prompt_tokens": 100}})

        await gate_pace(
            self.cfg,
            {spec.iid for spec in self.cfg.engines},
            Report(),
            repeats=3,
            transport=httpx.MockTransport(answer),
        )
        self.assertEqual(len(bodies), 3 * len(self.cfg.engines))
        salts = {body["cache_salt"] for body in bodies}
        self.assertEqual(len(salts), len(bodies))
        self.assertEqual({body["prompt"] for body in bodies}, {engine_gates.PACE_PROMPT})

    async def test_pace_small_fleets_require_individual_evidence(self):
        slow, report = await self.pace([1, 1, 1, 1])
        self.assertEqual(slow, set())
        self.assertEqual(len(report.skipped), 1)
        self.assertIn("e0, e3", report.skipped[0])
        store = ProfileStore(self.cfg.profiles_path.with_name("single-profile.json"))
        store.put(profile("e0"))
        slow, report = await self.pace([0.1, 0.1, 0.1, 0.1], store=store)
        self.assertEqual(slow, set())
        self.assertIn("missing evidence for e3", report.skipped[0])

    async def test_pace_median_rejects_the_slow_peer(self):
        self.cfg.engines.append(replace(self.cfg.engines[-1], iid="e4"))
        slow, report = await self.pace([1, 1.5, 1.5001], repeats=1)
        self.assertEqual(slow, set())
        self.assertEqual(report.skipped, [])
        slow, report = await self.pace([1, 1, 1.5001], repeats=1)
        self.assertEqual(slow, {"e4"})
        self.assertIn("fleet median", report.failed[0])

    async def test_pace_rejects_invalid_prompt_counts_for_profile_comparison(self):
        store = ProfileStore(self.cfg.profiles_path)
        for count in (None, 0, -1, True, "100"):
            with self.subTest(count=count):
                slow, report = await self.pace(
                    [0.1, 0.1],
                    payload={"usage": {"prompt_tokens": count}},
                    store=store,
                    live={"e0"},
                )
                self.assertEqual(slow, {"e0"})
                self.assertIn("exact usage.prompt_tokens", report.failed[0])
                self.assertIn("e3 pace: unreachable", report.skipped)

    async def test_pace_rejects_unusable_profile_predictions(self):
        for prediction in (0, -1, float("inf"), float("nan")):
            with self.subTest(prediction=prediction):
                row = SimpleNamespace(prefill_time=lambda n, value=prediction: value)
                actual = ProfileStore(self.cfg.profiles_path)
                with patch.object(actual, "get", return_value=row):
                    slow, report = await self.pace([1, 1], store=actual, live={"e0"})
                self.assertEqual(slow, {"e0"})
                self.assertIn("positive and finite", report.failed[0])

    async def test_pace_probe_errors_fail_the_engine_and_stop_its_repeats(self):
        for failure in (503, httpx.ReadTimeout("pace")):
            calls = []

            def handle(request, failure=failure, calls=calls):
                calls.append(request.url.path)
                if isinstance(failure, Exception):
                    raise failure
                return httpx.Response(failure)

            with self.subTest(failure=failure):
                report = Report()
                slow = await gate_pace(
                    self.cfg, {"e0"}, report, repeats=3, transport=httpx.MockTransport(handle)
                )
                self.assertEqual(slow, {"e0"})
                self.assertEqual(len(report.failed), 1)
                self.assertEqual(calls, ["/v1/completions"])

    async def test_pace_adapts_a_context_overflow_using_the_live_tokenizer(self):
        prompts = []

        def handle(request):
            body = json.loads(request.content)
            if request.url.path == "/tokenize":
                return httpx.Response(
                    200,
                    json={"count": len(body["prompt"].split()) + 1, "max_model_len": 4096},
                )
            prompts.append(body["prompt"])
            if len(body["prompt"].split()) + 2 > 4096:
                return httpx.Response(400, json={"error": {"message": "context overflow"}})
            return httpx.Response(
                200, json={"usage": {"prompt_tokens": len(body["prompt"].split()) + 1}}
            )

        report = Report()
        slow = await gate_pace(
            self.cfg,
            {"e0"},
            report,
            repeats=1,
            transport=httpx.MockTransport(handle),
        )
        self.assertEqual(slow, set())
        self.assertEqual(report.failed, [])
        self.assertEqual(len(prompts), 2)
        self.assertLess(len(prompts[1]), len(prompts[0]))

    async def test_orchestration_gates_transfer_and_preserves_configuration(self):
        for blocked in (None, "contract", "model", "pace", "skip"):
            with self.subTest(blocked=blocked), ExitStack() as stack:
                client = SimpleNamespace(aclose=AsyncMock())
                constructor = stack.enter_context(
                    patch.object(preflight, "EngineClient", return_value=client)
                )
                calls = {}
                for name, value in (
                    ("reach", {"e0", "e3"}),
                    ("contract", set()),
                    ("model", set()),
                    ("pace", set()),
                    ("tokenize", None),
                    ("hca", {"e0": "reading"}),
                    ("produce", {"e0": "descriptor"}),
                    ("consume", None),
                ):
                    calls[name] = stack.enter_context(
                        patch.object(
                            preflight,
                            f"gate_{name}",
                            new=AsyncMock(return_value={"e0"} if name == blocked else value),
                        )
                    )
                store = stack.enter_context(
                    patch.object(preflight, "gate_profile", return_value="store")
                )
                stack.enter_context(
                    patch.object(
                        preflight, "gate_profile_generation", new=AsyncMock(return_value=set())
                    )
                )
                slo = stack.enter_context(patch.object(preflight, "gate_slo"))
                report = Report()
                self.assertEqual(
                    await preflight.run(
                        self.cfg, mesh=False, skip_kv=blocked == "skip", repeats=3, report=report
                    ),
                    0,
                )
                client.aclose.assert_awaited_once()
                store.assert_called_once_with(self.cfg, report)
                slo.assert_called_once()
                self.assertEqual(slo.call_args.args[:3], (self.cfg, "store", report))
                self.assertEqual(slo.call_args.args[3].status, "uncalibrated")
                self.assertEqual(
                    constructor.call_args.kwargs["prefill_timeout_s"], self.cfg.prefill_timeout_s
                )
                if blocked is None:
                    calls["hca"].assert_awaited_once_with(self.cfg, {"e0", "e3"}, report)
                    calls["consume"].assert_awaited_once_with(
                        self.cfg,
                        {"e0", "e3"},
                        {"e0": "descriptor"},
                        client,
                        report,
                        False,
                        3,
                        hca={"e0": "reading"},
                        key=ANY,
                    )
                    self.assertEqual(report.skipped, [])
                else:
                    calls["produce"].assert_not_awaited()
                    calls["consume"].assert_not_awaited()
                    self.assertEqual(len(report.skipped), 1)

    async def test_orchestration_restores_the_roles_engines_served(self):
        switcher, roles = SimpleNamespace(engine_held=True), {"http://e0": ("prefill", None)}
        client = SimpleNamespace(aclose=AsyncMock())
        with (
            patch.object(preflight, "EngineClient", return_value=client),
            patch.object(EngineBackend, "role_switcher", return_value=switcher),
            patch.object(preflight, "gate_reach", new=AsyncMock(return_value={"e0"})),
            patch.object(preflight, "_live_roles", new=AsyncMock(return_value=roles)),
            patch.object(preflight, "colocated_restart_risk", side_effect=RuntimeError("late")),
            patch.object(preflight, "restore_roles", new=AsyncMock()) as restore,
            self.assertRaisesRegex(RuntimeError, "late"),
        ):
            await preflight.run(self.cfg, mesh=False, skip_kv=False)
        restore.assert_awaited_once()
        self.assertEqual(restore.call_args.args[0], switcher)
        self.assertEqual(restore.call_args.args[2], roles)
        client.aclose.assert_awaited_once()

    async def test_orchestration_closes_client_on_gate_exception(self):
        client = SimpleNamespace(aclose=AsyncMock())
        with (
            patch.object(preflight, "EngineClient", return_value=client),
            patch.object(preflight, "gate_reach", side_effect=RuntimeError("probe failed")),
            self.assertRaisesRegex(RuntimeError, "probe failed"),
        ):
            await preflight.run(self.cfg, mesh=False, skip_kv=False)
        client.aclose.assert_awaited_once()

    async def test_orchestration_returns_failure_for_a_recorded_gate_error(self):
        client = SimpleNamespace(aclose=AsyncMock())
        report = Report(failed=["earlier gate failed"])
        with ExitStack() as stack:
            stack.enter_context(patch.object(preflight, "EngineClient", return_value=client))
            for name, value in (
                ("reach", set()),
                ("contract", set()),
                ("model", set()),
                ("pace", set()),
                ("tokenize", None),
            ):
                stack.enter_context(
                    patch.object(preflight, f"gate_{name}", new=AsyncMock(return_value=value))
                )
            stack.enter_context(patch.object(preflight, "gate_profile"))
            stack.enter_context(
                patch.object(
                    preflight, "gate_profile_generation", new=AsyncMock(return_value=set())
                )
            )
            stack.enter_context(patch.object(preflight, "gate_slo"))
            self.assertEqual(await preflight.run(self.cfg, False, True, report=report), 1)
        client.aclose.assert_awaited_once()

    async def _calibrated_engines(self):
        contract = self.cfg.engine_contract
        values = dict.fromkeys(contract.fields(), "fixture")
        launches = {spec.iid: {"args": ["--max-num-seqs", "64"]} for spec in self.cfg.engines}
        starts = dict.fromkeys(launches, 100.0)
        hosts = {httpx.URL(spec.url).host: spec.iid for spec in self.cfg.engines}

        def handle(request):
            iid = hosts[request.url.host]
            if request.url.path == "/version":
                return httpx.Response(200, json={"version": contract.engine_version})
            if request.url.path == "/metrics":
                return httpx.Response(200, text=f"process_start_time_seconds {starts[iid]}\n")
            identity = EngineIdentity(contract.engine_version, starts[iid])
            document = AttestationDocument(contract, values, launches[iid])
            return httpx.Response(200, json=make_attestation(document, identity))

        transport = httpx.MockTransport(handle)
        live = {
            spec.iid: await read_generation(self.cfg, spec, timeout_s=1, transport=transport)
            for spec in self.cfg.engines
        }
        path = self.cfg.profiles_path.parent / "calibration.json"
        document = calibration_document(
            self.cfg,
            {iid: generation.digest for iid, generation in live.items()},
            {iid: generation.process_start_time_seconds for iid, generation in live.items()},
        )
        path.write_text(json.dumps(document))
        self.cfg.first_token_calibration_path = path
        return launches, starts, transport

    async def test_calibration_gate_reports_measured_and_reused_engines(self):
        _, starts, transport = await self._calibrated_engines()
        limits = "candidate 0.800s, deadline 2.5s"
        for relaunched, line, engines in (
            (
                False,
                f"first-token calibration measured on the running engines: {limits}",
                {"e0": "measured", "e3": "measured"},
            ),
            (
                True,
                "first-token calibration reused for e3: launch unchanged since capture; " + limits,
                {"e0": "measured", "e3": "reused"},
            ),
        ):
            with self.subTest(relaunched=relaunched):
                starts["e3"] = 101.0 if relaunched else 100.0
                report = Report()
                with redirect_stdout(io.StringIO()) as output:
                    await engine_gates.gate_calibration(self.cfg, report, transport)
                self.assertEqual(output.getvalue().splitlines(), ["calibration", f"  ok    {line}"])
                self.assertEqual((report.failed, report.warnings), ([], []))
                self.assertEqual(
                    report.calibration,
                    {
                        "status": "reused" if relaunched else "measured",
                        "captured_at_unix": 1000.0,
                        "candidate_deadline_s": 0.8,
                        "engines": engines,
                        "path": str(self.cfg.first_token_calibration_path),
                    },
                )

    async def test_calibration_gate_warns_without_a_path(self):
        report = Report()
        await engine_gates.gate_calibration(self.cfg, report)
        self.assertEqual(report.warnings, [UNCALIBRATED])
        self.assertEqual(report.failed, [])
        self.assertEqual(
            report.calibration,
            {
                "status": "uncalibrated",
                "captured_at_unix": None,
                "candidate_deadline_s": None,
                "engines": {},
                "path": None,
            },
        )

    async def test_calibration_gate_fails_a_changed_launch(self):
        launches, starts, transport = await self._calibrated_engines()
        launches["e3"] = {"args": ["--max-num-seqs", "32"]}
        starts["e3"] = 101.0
        report = Report()
        await engine_gates.gate_calibration(self.cfg, report, transport)
        self.assertEqual(report.failed, ["e3 process differs from first-token calibration"])
        self.assertEqual(
            report.calibration,
            {
                "status": "rejected",
                "captured_at_unix": None,
                "candidate_deadline_s": None,
                "engines": {},
                "path": str(self.cfg.first_token_calibration_path),
            },
        )

    async def test_calibration_gate_accepts_evidence_for_a_pinned_engine(self):
        _, _, transport = await self._calibrated_engines()
        self.cfg.engines[1] = replace(self.cfg.engines[1], pin=True)
        report = Report()
        with redirect_stdout(io.StringIO()):
            await engine_gates.gate_calibration(self.cfg, report, transport)
        self.assertEqual((report.failed, report.calibration["status"]), ([], "measured"))

    async def test_calibration_gate_names_the_fix_for_a_failed_sidecar_or_timeout(self):
        _, _, transport = await self._calibrated_engines()
        e3 = httpx.URL(self.cfg.engines[1].url).host

        def sidecar_down(request):
            if request.url.host == e3 and request.url.path == "/v1/attestation":
                return httpx.Response(503)
            return transport.handler(request)

        report = Report()
        await engine_gates.gate_calibration(self.cfg, report, httpx.MockTransport(sidecar_down))
        self.assertEqual(len(report.failed), 1)
        self.assertRegex(
            report.failed[0],
            r"(?s)^e3 process generation unreadable: .*; "
            r"restart its attestation sidecar if it answers HTTP 503$",
        )
        self.cfg.first_token_timeout_s = 0.5
        report = Report()
        await engine_gates.gate_calibration(self.cfg, report, transport)
        self.assertEqual(
            report.failed,
            [
                "engine.first_token_timeout_s 0.5s is not above measured calibration candidate "
                "0.8s; raise engine.first_token_timeout_s"
            ],
        )

    async def test_profile_generation_gate_names_the_sidecar_fix(self):
        _, _, transport = await self._calibrated_engines()
        e3 = httpx.URL(self.cfg.engines[1].url).host

        def sidecar_down(request):
            if request.url.host == e3 and request.url.path == "/v1/attestation":
                return httpx.Response(503)
            return transport.handler(request)

        report = Report()
        store = ProfileStore(self.cfg.profiles_path)
        with redirect_stdout(io.StringIO()):
            unsafe = await profiles.gate_profile_generation(
                self.cfg, store, {"e0", "e3"}, report, httpx.MockTransport(sidecar_down)
            )
        self.assertIn("e3", unsafe)
        self.assertRegex(
            report.failed[-1],
            r"(?s)^e3 profile generation unreadable: .*; "
            r"restart its attestation sidecar if it answers HTTP 503$",
        )

    async def _run_without_kv(self, **kwargs):
        client = SimpleNamespace(healthy=AsyncMock(return_value=True), aclose=AsyncMock())
        with ExitStack() as stack:
            stack.enter_context(patch.object(preflight, "EngineClient", return_value=client))
            stack.enter_context(
                patch.object(
                    preflight, "colocated_restart_risk", new=AsyncMock(return_value="restart risk")
                )
            )
            for name, value in (("contract", set()), ("model", set()), ("pace", set())):
                stack.enter_context(
                    patch.object(preflight, f"gate_{name}", new=AsyncMock(return_value=value))
                )
            stack.enter_context(patch.object(preflight, "gate_tokenize", new=AsyncMock()))
            stack.enter_context(patch.object(preflight, "gate_profile"))
            stack.enter_context(
                patch.object(
                    preflight, "gate_profile_generation", new=AsyncMock(return_value=set())
                )
            )
            stack.enter_context(patch.object(preflight, "gate_slo"))
            set_data = stack.enter_context(patch.object(preflight.results, "set_data"))
            output = stack.enter_context(redirect_stdout(io.StringIO()))
            self.assertEqual(await preflight.run(self.cfg, mesh=False, skip_kv=True, **kwargs), 0)
        return output.getvalue().splitlines(), set_data

    async def test_preflight_activity_reports_live_engines_and_each_gate(self):
        activity = ToolActivity("preflight")
        await self._run_without_kv(activity=activity)
        text = activity.render()
        for iid in ("e0", "e3"):
            self.assertIn(
                f'narwhal_tool_engine_in_use{{operation="preflight",iid="{iid}"}} 1', text
            )
        self.assertIn('narwhal_tool_steps_completed{operation="preflight"} 11', text)
        self.assertIn('narwhal_tool_steps_total{operation="preflight"} 11', text)

    async def test_preflight_result_data_includes_first_token_calibration(self):
        lines, set_data = await self._run_without_kv()
        start = lines.index("reach")
        self.assertEqual(
            lines[start : start + 6],
            [
                "reach",
                "  ok    e0 /health",
                "  ok    e3 /health",
                "  WARN  restart risk",
                "calibration",
                f"  WARN  {UNCALIBRATED}",
            ],
        )
        data = set_data.call_args.args[0]
        self.assertEqual(
            data["first_token_calibration"],
            {
                "status": "uncalibrated",
                "captured_at_unix": None,
                "candidate_deadline_s": None,
                "engines": {},
                "path": None,
            },
        )

    async def test_a_decode_reply_can_report_its_own_kv_transfer(self):
        connector = NixlConnector()
        result = connector.prefill_result(
            {"kv_transfer_params": {"remote_engine_id": "e", "remote_block_ids": [0]}},
            url=self.cfg.engines[0].url,
            endpoint="/v1/completions",
            request_id="request",
        )
        calls = []

        def output(seconds):
            async def decode(*args, **kwargs):
                calls.append((args[3], kwargs.get("trailer")))
                yield [parse_event('data: {"choices":[{"text":"x","token_ids":[1]}]}')]
                yield [parse_event("data: [DONE]"), parse_event(f'data: {{"kv_s": {seconds}}}')]

            return decode

        dialect = type(load_backend(self.cfg.backend).dialect)

        def reported(self, payloads):
            return next((p["kv_s"] for p in payloads if "kv_s" in p), None)

        pair = [(self.cfg.engines[0].iid, self.cfg.engines[1].iid)]
        src, dst = pair[0]
        snapshot = {
            "iid": src,
            "engine_version": "0.29.0",
            "process_start_time_seconds": 1.0,
            "attestation_digest": "sha256:a",
            "transfer_count": None,
            "transfer_seconds_sum": None,
        }
        outcomes = []
        for seconds in (0.25, "null"):
            client = HandoffClient(prefill=AsyncMock(return_value=result), decode=output(seconds))
            with (
                patch.object(dialect, "transfer_report_headers", {"x-report": "1"}),
                patch.object(dialect, "leg_transfer_seconds", reported),
                patch.object(transfer, "validation_pairs", return_value=pair),
                patch.object(transfer, "pair_snapshot", new=AsyncMock(return_value=snapshot)),
            ):
                report = Report()
                await gate_consume(
                    self.cfg,
                    {src, dst},
                    {src: result, dst: result},
                    client,
                    report,
                    True,
                    evidence=report.pairs,
                )
            outcomes.append(report)
        self.assertEqual(outcomes[0].failed, [])
        self.assertEqual(
            (
                outcomes[0].pairs[0]["transfer_count_delta"],
                outcomes[0].pairs[0]["transfer_seconds"],
            ),
            (1.0, 0.25),
        )
        self.assertIn("produced no observed consumer KV transfer", outcomes[1].failed[0])
        self.assertEqual(calls[0], ({"x-report": "1"}, True))

    async def test_produce_failure_and_consume_empty_output_are_failures(self):
        connector = NixlConnector()
        result = connector.prefill_result(
            {"kv_transfer_params": {"remote_engine_id": "e0", "remote_block_ids": [0]}},
            url=self.cfg.engines[0].url,
            endpoint="/v1/completions",
            request_id="p",
        )
        client = HandoffClient(
            prefill=AsyncMock(
                side_effect=[result, EngineError("prefill", "http://e", 500, "failed")]
            )
        )
        report = Report()
        produced = await gate_produce(self.cfg, {"e0", "e3"}, client, report)
        self.assertEqual(set(produced), {"e0"})
        # A probe that the model would end at once still hands off.
        self.assertTrue(client.prefill.await_args_list[0].args[2]["ignore_eos"])
        self.assertEqual(len(report.failed), 1)

        async def empty(*args, **kwargs):
            yield [parse_event('data: {"choices":[]}')]

        client.prefill = AsyncMock(return_value=result)
        client.decode = empty
        report = Report()
        await gate_consume(
            self.cfg, {"e0", "e3"}, {"e0": result, "e3": result}, client, report, mesh=False
        )
        self.assertEqual(len(report.failed), 2)

    async def test_consume_attempts_salt_both_legs_with_a_fresh_value(self):
        connector = NixlConnector()
        result = connector.prefill_result(
            {"kv_transfer_params": {"remote_engine_id": "e0", "remote_block_ids": [0]}},
            url=self.cfg.engines[0].url,
            endpoint="/v1/completions",
            request_id="p",
        )
        decoded = []

        async def output(url, endpoint, body, headers, params, **kwargs):
            decoded.append(body)
            yield [parse_event('data: {"choices":[{"text":"x","token_ids":[1]}]}')]

        client = HandoffClient(prefill=AsyncMock(return_value=result), decode=output)
        pair = [(self.cfg.engines[0].iid, self.cfg.engines[1].iid)]
        with patch.object(transfer, "validation_pairs", return_value=pair):
            report = Report()
            await gate_consume(
                self.cfg, set(pair[0]), dict.fromkeys(pair[0], result), client, report, True, 3
            )
        self.assertEqual(report.failed, [])
        produced = [call.args[2] for call in client.prefill.await_args_list]
        self.assertEqual(len(produced), 3)
        self.assertEqual(
            [body["cache_salt"] for body in decoded], [body["cache_salt"] for body in produced]
        )
        self.assertEqual(len({body["cache_salt"] for body in produced}), 3)
        self.assertTrue(all(body["min_tokens"] == 4 and body["ignore_eos"] for body in decoded))

    async def test_hca_gate_reads_each_sidecar_that_publishes_its_hca(self):
        status = {"engine-0.invalid": 200, "engine-3.invalid": 404}

        def sidecar(request):
            self.assertEqual(request.url.path, "/v1/hca")
            code = status[request.url.host]
            if code != 200:
                return httpx.Response(code, json={"detail": "HCA port unreadable: gone"})
            reading = {"device": "mlx5_0", "port": 1, "boot_id": "a", "port_xmit_data": 7}
            return httpx.Response(200, json=reading)

        report = Report()
        ports = await transfer.gate_hca(
            self.cfg, {"e0", "e3"}, report, httpx.MockTransport(sidecar)
        )
        self.assertEqual(set(ports), {"e0"})
        self.assertEqual(report.failed, [])
        status["engine-3.invalid"] = 503
        report = Report()
        ports = await transfer.gate_hca(
            self.cfg, {"e0", "e3"}, report, httpx.MockTransport(sidecar)
        )
        self.assertEqual(set(ports), {"e0"})
        self.assertEqual(len(report.failed), 1)
        self.assertRegex(report.failed[0], r"^e3 HCA counters: .* HTTP 503: HCA port unreadable")

    async def test_hca_gate_needs_the_counters_only_for_an_engine_with_a_same_host_peer(self):
        missing = "/sys/class/infiniband/mlx5_0/ports/1/counters/port_xmit_data: missing"
        boots = {"engine-0.invalid": "a", "engine-3.invalid": "b"}

        def sidecar(request):
            host = request.url.host
            reading = {"device": "mlx5_0", "port": 1, "boot_id": boots[host]}
            if host == "engine-0.invalid":
                reading.update(port_xmit_data=None, counter_error=missing)
            else:
                reading["port_xmit_data"] = 7
            return httpx.Response(200, json=reading)

        transport = httpx.MockTransport(sidecar)
        report = Report()
        with redirect_stdout(io.StringIO()) as printed:
            ports = await transfer.gate_hca(self.cfg, {"e0", "e3"}, report, transport)
        self.assertEqual((set(ports), report.failed), ({"e3"}, []))
        self.assertIn(
            "e0 sends KV through HCA mlx5_0:1 and has no same-host peer; the same-host HCA "
            "check does not apply",
            printed.getvalue(),
        )
        # On one host the pair's KV must be seen crossing the HCA, so the counter is needed.
        boots["engine-3.invalid"] = "a"
        report = Report()
        with redirect_stdout(io.StringIO()):
            ports = await transfer.gate_hca(self.cfg, {"e0", "e3"}, report, transport)
        self.assertEqual(set(ports), {"e3"})
        self.assertEqual(
            report.failed,
            [
                "e0 HCA mlx5_0:1 counters are unreadable, and its same-host KV with e3 needs "
                f"them: {missing}"
            ],
        )

    async def test_hca_gate_tells_hosts_apart_by_the_node_each_reading_names(self):
        # Kubernetes nodes that run in containers share their kernel, and with it a boot ID.
        missing = "/sys/class/infiniband/mlx5_0/ports/1/counters/port_xmit_data: missing"
        hosts = {"engine-0.invalid": "node-a", "engine-3.invalid": "node-b"}

        def sidecar(request):
            reading = {"device": "mlx5_0", "port": 1, "boot_id": "shared", "port_xmit_data": None}
            reading["counter_error"] = missing
            if hosts[request.url.host] is not None:
                reading["host"] = hosts[request.url.host]
            return httpx.Response(200, json=reading)

        transport = httpx.MockTransport(sidecar)
        report = Report()
        with redirect_stdout(io.StringIO()):
            await transfer.gate_hca(self.cfg, {"e0", "e3"}, report, transport)
        self.assertEqual(report.failed, [])
        for named in ("node-a", None):
            # One node, or a reading that names no host, as on SSH hosts: the boot ID decides.
            hosts["engine-3.invalid"] = named
            hosts["engine-0.invalid"] = named
            report = Report()
            with redirect_stdout(io.StringIO()):
                await transfer.gate_hca(self.cfg, {"e0", "e3"}, report, transport)
            self.assertEqual(len(report.failed), 2, named)

    async def test_a_one_node_ucx_tcp_fleet_passes_the_hca_gate_with_no_hca_readings(self):
        # ucx_tcp engines send KV over the node's network: their sidecars publish no HCA port,
        # so preflight needs no HCA counters, which a node in a container may not expose.
        def sidecar(request):
            self.assertEqual(request.url.path, "/v1/hca")
            return httpx.Response(404, json={"detail": "Not Found"})

        report = Report()
        with redirect_stdout(io.StringIO()) as printed:
            ports = await transfer.gate_hca(
                self.cfg, {"e0", "e3"}, report, httpx.MockTransport(sidecar)
            )
        self.assertEqual((ports, report.failed), ({}, []))
        self.assertEqual(printed.getvalue(), "")

    async def test_a_mixed_layout_still_needs_the_counters_of_its_same_node_pair(self):
        # Two ucx_rdma engines share node-a and a third runs on node-b: the pair on node-a
        # still needs readable counters, and the engine on node-b needs none.
        missing = "/sys/class/infiniband/mlx5_0/ports/1/counters/port_xmit_data: missing"
        third = replace(
            self.cfg.engines[-1],
            iid="e4",
            url="http://engine-4.invalid:8000",
            attestation_url="http://engine-4.invalid:8001/v1/attestation",
        )
        self.cfg.engines.append(third)
        hosts = {"engine-0.invalid": "node-a", "engine-3.invalid": "node-a"}

        def sidecar(request):
            host = request.url.host
            reading = {"device": "mlx5_0", "port": 1, "boot_id": "shared"}
            if host in hosts:
                reading.update(host=hosts[host], port_xmit_data=None, counter_error=missing)
            else:
                reading.update(host="node-b", port_xmit_data=7)
            return httpx.Response(200, json=reading)

        report = Report()
        with redirect_stdout(io.StringIO()):
            ports = await transfer.gate_hca(
                self.cfg, {"e0", "e3", "e4"}, report, httpx.MockTransport(sidecar)
            )
        self.assertEqual(set(ports), {"e4"})
        self.assertEqual(len(report.failed), 2, report.failed)
        for iid, peer in (("e0", "e3"), ("e3", "e0")):
            self.assertIn(
                f"{iid} HCA mlx5_0:1 counters are unreadable, and its same-host KV with {peer} "
                f"needs them: {missing}",
                report.failed,
            )

    async def test_hca_gate_skips_the_same_host_check_of_a_port_without_counter_files(self):
        # A node in a network namespace of its own lists its HCA port without counter files.
        missing = "/sys/class/infiniband/mlx5_0/ports/1/counters/port_xmit_data: missing"
        hosts = {"engine-0.invalid": "node-a", "engine-3.invalid": "node-a"}

        def sidecar(request):
            reading = {"device": "mlx5_0", "port": 1, "boot_id": "shared"}
            reading["host"] = hosts[request.url.host]
            if request.url.host == "engine-0.invalid":
                reading.update(port_xmit_data=None, counter_error=missing, counter_missing=True)
            else:
                reading["port_xmit_data"] = 7
            return httpx.Response(200, json=reading)

        report = Report()
        with redirect_stdout(io.StringIO()) as printed:
            ports = await transfer.gate_hca(
                self.cfg, {"e0", "e3"}, report, httpx.MockTransport(sidecar)
            )
        self.assertEqual(set(ports), {"e3"})
        self.assertEqual((report.failed, report.skipped), ([], []))
        self.assertEqual(report.hca_unchecked, ["e0"])
        self.assertIn(
            "  SKIP  e0 on node-a: same-host HCA check skipped, because HCA mlx5_0:1 has no "
            "counter files. Its KV with e3 goes unchecked\n",
            printed.getvalue(),
        )
        # An engine with a counter on the same node is still checked.
        self.assertIn("  ok    e3 sends KV through HCA mlx5_0:1\n", printed.getvalue())

    async def test_directed_evidence_lists_the_engines_left_without_an_hca_check(self):
        fleet_path = self.cfg.profiles_path.parent / "fleet.json"
        fleet_path.write_text("{}")
        evidence_path = fleet_path.parent / "kv-evidence.json"
        report = Report(hca_unchecked=["e0"])
        digest = sha256(fleet_path.read_bytes()).hexdigest()
        evidence.write_directed_evidence(
            self.cfg, report, 1, evidence_path, fleet_path, digest, None
        )
        document = json.loads(evidence_path.read_text())
        self.assertEqual((document["status"], document["hca_unchecked"]), ("passed", ["e0"]))

    async def test_consume_requires_same_host_kv_to_cross_the_producer_hca(self):
        connector = NixlConnector()
        result = connector.prefill_result(
            {"kv_transfer_params": {"remote_engine_id": "e0", "remote_block_ids": [0]}},
            url=self.cfg.engines[0].url,
            endpoint="/v1/completions",
            request_id="p",
        )

        async def output(*args, **kwargs):
            yield [parse_event('data: {"choices":[{"text":"x","token_ids":[1]}]}')]

        def reading(boot, words=0):
            return {"device": "mlx5_0", "port": 1, "boot_id": boot, "port_xmit_data": words}

        src, dst = (spec.iid for spec in self.cfg.engines)
        same = {src: reading("a"), dst: reading("a")}

        async def consume(hca, readings, pairs=None):
            client = HandoffClient(prefill=AsyncMock(return_value=result), decode=output)
            report = Report()
            reader = AsyncMock(side_effect=readings)
            printed = io.StringIO()
            with ExitStack() as stack:
                stack.enter_context(patch.object(transfer, "read_hca_counters", new=reader))
                stack.enter_context(redirect_stdout(printed))
                if pairs is not None:
                    stack.enter_context(
                        patch.object(
                            transfer,
                            "validation_pairs",
                            side_effect=lambda specs, mesh=False: (
                                validation_pairs(specs, True) if mesh else pairs
                            ),
                        )
                    )
                await gate_consume(
                    self.cfg,
                    {src, dst},
                    {src: result, dst: result},
                    client,
                    report,
                    pairs is None,
                    hca=hca,
                )
            return report, reader, printed.getvalue()

        def counters(*words):
            return [reading("a", value) for value in words]

        report, reader, printed = await consume(same, counters(10, 30, 5, 9))
        self.assertEqual((report.failed, report.skipped), ([], []))
        self.assertEqual(reader.await_count, 4)
        self.assertIn(f"ok    {src} -> {dst} sent 80 bytes through {src}'s HCA", printed)
        self.assertIn(f"ok    {dst} -> {src} sent 16 bytes through {dst}'s HCA", printed)

        report, _, _ = await consume(same, counters(10, 10, 5, 9))
        self.assertEqual(
            report.failed,
            [
                f"{src} -> {dst}: same-host KV left no traffic on {src}'s HCA mlx5_0:1, so UCX "
                "moved it through shared memory or CUDA IPC"
            ],
        )

        report, reader, _ = await consume({src: reading("a"), dst: reading("b")}, [])
        self.assertEqual((report.failed, report.skipped), ([], []))
        reader.assert_not_awaited()

        report, _, _ = await consume(same, counters(10, 30), pairs=[(src, dst)])
        self.assertEqual(report.failed, [])
        self.assertEqual(
            report.skipped,
            [
                f"{dst} HCA path: no probe sent KV from {dst} to {src} on its host; "
                "run the full mesh to check it"
            ],
        )

        report, _, _ = await consume(same, [*counters(10), reading("b", 30), *counters(5, 9)])
        self.assertEqual(len(report.failed), 1)
        self.assertIn("no longer publishes HCA mlx5_0:1", report.failed[0])

    async def test_directed_kv_evidence_requires_a_live_transfer_and_stable_process(self):
        connector = NixlConnector()
        result = connector.prefill_result(
            {
                "kv_transfer_params": {
                    "remote_engine_id": "engine",
                    "remote_block_ids": [0],
                    "remote_host": "192.0.2.1",
                    "remote_port": 5701,
                    "transfer_mode": "pull",
                }
            },
            url=self.cfg.engines[0].url,
            endpoint="/v1/completions",
            request_id="request",
        )

        async def output(*args, **kwargs):
            yield [parse_event('data: {"choices":[{"text":"x","token_ids":[1]}]}')]

        client = HandoffClient(prefill=AsyncMock(return_value=result), decode=output)

        def snapshot(iid, *, start=100.0, transfers=0.0):
            return {
                "iid": iid,
                "engine_version": "0.29.0",
                "process_start_time_seconds": start,
                "attestation_digest": "sha256:attested",
                "transfer_count": transfers,
                "transfer_seconds_sum": transfers * 0.2,
            }

        pair = [(self.cfg.engines[0].iid, self.cfg.engines[1].iid)]
        src, dst = pair[0]
        with (
            patch.object(transfer, "validation_pairs", return_value=pair),
            patch.object(
                transfer,
                "pair_snapshot",
                new=AsyncMock(
                    side_effect=[
                        snapshot(src),
                        snapshot(dst),
                        snapshot(src),
                        snapshot(dst, transfers=1.0),
                    ]
                ),
            ),
        ):
            report = Report()
            await gate_consume(
                self.cfg,
                {src, dst},
                {src: result, dst: result},
                client,
                report,
                True,
                evidence=report.pairs,
            )
        self.assertEqual(report.failed, [])
        self.assertEqual(report.pairs[0]["status"], "passed")
        self.assertEqual(report.pairs[0]["transfer_seconds"], 0.2)
        self.assertEqual(report.pairs[0]["remote_port"], 5701)
        self.assertIsInstance(report.pairs[0]["first_token_seconds"], float)

        with (
            patch.object(transfer, "validation_pairs", return_value=pair),
            patch.object(
                transfer,
                "pair_snapshot",
                new=AsyncMock(
                    side_effect=[
                        snapshot(src),
                        snapshot(dst),
                        snapshot(src, start=101.0),
                        snapshot(dst, transfers=1.0),
                    ]
                ),
            ),
        ):
            report = Report()
            await gate_consume(
                self.cfg,
                {src, dst},
                {src: result, dst: result},
                client,
                report,
                True,
                evidence=report.pairs,
            )
        self.assertEqual(report.pairs[0]["status"], "failed")
        self.assertIn("process or attestation changed", report.failed[0])

    async def test_consume_bounds_stalled_stream_when_gap_timeout_is_disabled(self):
        self.cfg.request_timeout_s = 60
        self.cfg.decode_read_timeout_s = 0
        src, dst = self.cfg.engines[0].iid, self.cfg.engines[1].iid
        closed = asyncio.Event()
        deadlines: list[asyncio.Timeout] = []

        class RecordedDeadline:
            def __getattr__(self, name):
                return getattr(asyncio, name)

            def timeout(self, delay):
                deadlines.append(asyncio.timeout(delay))
                return deadlines[-1]

        class StalledStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"text":"x","token_ids":[1]}]}\n\n'
                await asyncio.Event().wait()

            async def aclose(self):
                closed.set()

        payload = {"kv_transfer_params": {"remote_engine_id": "engine", "remote_block_ids": [0]}}

        def answer(request):
            if json.loads(request.content).get("stream"):
                return httpx.Response(200, stream=StalledStream())
            return httpx.Response(200, json=payload)

        client = EngineClient(
            **vllm_engine(),
            read_timeout_s=self.cfg.decode_read_timeout_s,
            **engine_transports(answer),
        )
        decode_handoff = client.decode_handoff

        async def expire_after_first_batch(*args, **kwargs):
            async for batch in decode_handoff(*args, **kwargs):
                yield batch
                # The stream stalls after this token, so the request deadline expires mid-stream.
                deadlines[0].reschedule(asyncio.get_running_loop().time())

        result = NixlConnector().prefill_result(
            payload,
            url=self.cfg.engines[0].url,
            endpoint="/v1/completions",
            request_id="request",
        )
        try:
            with (
                patch.object(transfer, "validation_pairs", return_value=[(src, dst)]),
                patch.object(
                    transfer, "pair_snapshot", new=AsyncMock(return_value={"iid": src})
                ) as snapshot,
                patch.object(transfer, "asyncio", RecordedDeadline()),
                patch.object(client, "decode_handoff", expire_after_first_batch),
            ):
                report = Report()
                await asyncio.wait_for(
                    gate_consume(
                        self.cfg,
                        {src, dst},
                        {src: result, dst: result},
                        client,
                        report,
                        True,
                        evidence=report.pairs,
                    ),
                    timeout=5,
                )
        finally:
            await client.aclose()
        self.assertEqual(snapshot.await_count, 2)
        await asyncio.wait_for(closed.wait(), 5)
        self.assertEqual(report.pairs[0]["status"], "failed")
        self.assertEqual(report.pairs[0]["failure_kind"], "request_deadline_exceeded")
        self.assertIsInstance(report.pairs[0]["first_token_seconds"], float)
        self.assertIn("request deadline", report.failed[0])

    async def test_directed_kv_evidence_reports_side_channel_and_layout_failures(self):
        connector = NixlConnector()
        result = connector.prefill_result(
            {"kv_transfer_params": {"remote_engine_id": "engine", "remote_block_ids": [0]}},
            url=self.cfg.engines[0].url,
            endpoint="/v1/completions",
            request_id="request",
        )
        src, dst = self.cfg.engines[0].iid, self.cfg.engines[1].iid
        for detail in ("NIXL side channel connection refused", "incompatible cache layout"):

            async def failed(*args, failure_detail=detail, **kwargs):
                raise EngineError("decode", self.cfg.engines[1].url, 503, failure_detail)
                yield []

            client = HandoffClient(prefill=AsyncMock(return_value=result), decode=failed)
            with (
                patch.object(transfer, "validation_pairs", return_value=[(src, dst)]),
                patch.object(transfer, "pair_snapshot", new=AsyncMock(return_value={"iid": src})),
            ):
                report = Report()
                await gate_consume(
                    self.cfg,
                    {src, dst},
                    {src: result, dst: result},
                    client,
                    report,
                    True,
                    evidence=report.pairs,
                )
            self.assertEqual(report.pairs[0]["status"], "failed")
            self.assertIn(detail, report.failed[0])

    async def test_saved_directed_kv_evidence_expires_on_process_restart(self):
        fleet_path = self.cfg.profiles_path.parent / "fleet.json"
        fleet_path.write_text("{}")
        evidence_path = fleet_path.parent / "kv-evidence.json"

        def snapshot(iid, start=100.0):
            return {
                "iid": iid,
                "engine_version": "0.29.0",
                "process_start_time_seconds": start,
                "attestation_digest": "sha256:attested",
            }

        pairs = validation_pairs(self.cfg.engines, mesh=True)
        rows = [
            {
                "producer": src,
                "consumer": dst,
                "status": "passed",
                "producer_before": snapshot(src),
                "producer_after": snapshot(src),
                "consumer_before": snapshot(dst),
                "consumer_after": snapshot(dst),
                "output_tokens": 3,
                "transfer_count_delta": 1,
                "transfer_seconds": 0.2,
            }
            for src, dst in pairs
        ]
        evidence_path.write_text(
            json.dumps(
                {
                    "schema": "narwhal.directed-kv-evidence",
                    "schema_version": 1,
                    "status": "passed",
                    "failed": [],
                    "skipped": [],
                    "fleet_sha256": sha256(fleet_path.read_bytes()).hexdigest(),
                    "profile_sha256": sha256(self.cfg.profiles_path.read_bytes()).hexdigest(),
                    "contract_fingerprint": self.cfg.engine_contract.fingerprint(),
                    "expected_pairs": [list(pair) for pair in pairs],
                    "repeats": 1,
                    "pairs": rows,
                }
            )
        )
        with patch.object(
            evidence,
            "pair_snapshot",
            new=AsyncMock(side_effect=lambda cfg, iid, key=None: snapshot(iid)),
        ):
            self.assertEqual(
                await evidence.verify_directed_kv_evidence(self.cfg, fleet_path, evidence_path), []
            )
        with patch.object(
            evidence,
            "pair_snapshot",
            new=AsyncMock(side_effect=lambda cfg, iid, key=None: snapshot(iid, start=101.0)),
        ):
            failures = await evidence.verify_directed_kv_evidence(
                self.cfg, fleet_path, evidence_path
            )
        self.assertTrue(any("changed since KV qualification" in failure for failure in failures))

    async def test_directed_qualification_binds_the_full_mesh_and_profiles(self):
        digest = "sha256:" + "a" * 64
        for restart_at, repeats, changed_file in (
            (None, 1, None),
            (None, 2, None),
            (4, 1, None),
            (4, 2, None),
            (0, 1, None),
            (8, 1, None),
            (None, 1, "profiles"),
            (None, 1, "fleet"),
        ):
            with self.subTest(restart_at=restart_at, repeats=repeats, changed_file=changed_file):
                store = ProfileStore(self.cfg.profiles_path, load=False)
                for spec in self.cfg.engines:
                    store.put(profile(spec.iid, generation_digest=digest))
                fleet_path = self.cfg.profiles_path.parent / "fleet.json"
                self.cfg.save(fleet_path)
                evidence_path = fleet_path.parent / "mesh.json"
                evidence_path.unlink(missing_ok=True)
                snapshots = 0

                async def snapshot(
                    cfg,
                    iid,
                    restart_at=restart_at,
                    changed_file=changed_file,
                    fleet_path=fleet_path,
                    key=None,
                ):
                    nonlocal snapshots
                    restarted = iid == "e0" and restart_at is not None and snapshots >= restart_at
                    transfers = snapshots // 4 + (snapshots % 4 >= 2)
                    snapshots += 1
                    if changed_file is not None and snapshots == 5:
                        path = cfg.profiles_path if changed_file == "profiles" else fleet_path
                        path.write_text(path.read_text() + "\n")
                    return {
                        "iid": iid,
                        "engine_version": "0.29.0",
                        "process_start_time_seconds": 101.0 if restarted else 100.0,
                        "attestation_digest": "sha256:" + "b" * 64 if restarted else digest,
                        "transfer_count": transfers,
                        "transfer_seconds_sum": transfers * 0.2,
                    }

                async def output(*args, **kwargs):
                    yield [parse_event('data: {"choices":[{"text":"x","token_ids":[1]}]}')]

                result = NixlConnector().prefill_result(
                    {"kv_transfer_params": {"remote_engine_id": "e0", "remote_block_ids": [0]}},
                    url=self.cfg.engines[0].url,
                    endpoint="/v1/completions",
                    request_id="request",
                )
                client = HandoffClient(
                    prefill=AsyncMock(return_value=result), decode=output, aclose=AsyncMock()
                )
                report = Report()
                with ExitStack() as stack:
                    stack.enter_context(
                        patch.object(preflight, "EngineClient", return_value=client)
                    )
                    for name, value in (
                        ("reach", {"e0", "e3"}),
                        ("contract", set()),
                        ("model", set()),
                        ("pace", set()),
                        ("tokenize", None),
                        ("hca", {}),
                        ("produce", {"e0": result, "e3": result}),
                    ):
                        stack.enter_context(
                            patch.object(
                                preflight, f"gate_{name}", new=AsyncMock(return_value=value)
                            )
                        )
                    stack.enter_context(
                        patch.object(
                            profiles,
                            "read_generation",
                            new=AsyncMock(return_value=GenerationEvidence(digest, {}, 100.0)),
                        )
                    )
                    stack.enter_context(
                        patch.object(transfer, "pair_snapshot", new=AsyncMock(side_effect=snapshot))
                    )
                    stack.enter_context(
                        patch.object(evidence, "pair_snapshot", new=AsyncMock(side_effect=snapshot))
                    )
                    code = await preflight.run(
                        self.cfg,
                        mesh=True,
                        skip_kv=False,
                        repeats=repeats,
                        report=report,
                        evidence_out=evidence_path,
                        fleet_path=fleet_path,
                    )
                    saved = json.loads(evidence_path.read_text())
                    if restart_at is None and changed_file is None:
                        self.assertEqual(code, 0, report.failed)
                        self.assertEqual(saved["status"], "passed")
                        self.assertEqual(
                            await evidence.verify_directed_kv_evidence(
                                self.cfg, fleet_path, evidence_path
                            ),
                            [],
                        )
                    else:
                        self.assertEqual(code, 1)
                        self.assertEqual(saved["status"], "failed")
                        if restart_at == 4:
                            self.assertTrue(
                                any("differs across directed KV probes" in p for p in report.failed)
                            )
                        elif restart_at == 0:
                            self.assertTrue(
                                any("profile generation differs" in p for p in report.failed)
                            )
                        elif changed_file is not None:
                            self.assertTrue(
                                any(
                                    "changed during directed KV qualification" in p
                                    for p in report.failed
                                )
                            )
                client.aclose.assert_awaited_once()

    def test_pairs_respect_role_sets_and_cover_consumers(self):
        self.assertEqual(pairs_of([], ["d"], False), [])
        self.assertEqual(set(pairs_of(["p"], ["d1", "d2"], False)), {("p", "d1"), ("p", "d2")})
        self.assertEqual(set(pairs_of(["a", "b"], ["a", "b"], True)), {("a", "b"), ("b", "a")})

    def test_profile_gate_reports_stale_rows_and_error_limits(self):
        store = ProfileStore(self.cfg.profiles_path)
        store.put(profile("e0", decode_cv_mape=0.5))
        store.put(profile("stale"))
        report = Report()
        gate_profile(self.cfg, report)
        self.assertEqual(len(report.failed), 2)
        self.assertTrue(any("decode_cv_mape" in failure for failure in report.failed))
        self.assertTrue(any("stale" in failure for failure in report.failed))

    def test_profile_gate_warns_when_decode_stops_below_the_sequence_limit(self):
        """A recorded `max_num_seqs` above the profiled request range is a warning."""
        store = ProfileStore(self.cfg.profiles_path)
        for spec in self.cfg.engines:
            store.put(profile(spec.iid))
        samples = self.cfg.profiles_path.with_suffix(".samples.json")
        first = self.cfg.engines[0].iid
        measured = asdict(profile(first))
        other = asdict(profile(first, tpot_slope=1))
        below = f"{first} profile measures decode up to 16 requests and its limits file allows 64; "
        rerun = below + "re-run narwhal-profile with --limits"
        kv_bound = (
            below + "its sweep skipped cohorts that exceed its 100000 KV tokens; pass shorter "
            "--decode-input-lens, or lower the engine's sequence limit and regenerate the limits "
            "file, then re-run narwhal-profile with --limits"
        )
        skipped = [{"input_tokens": 8192, "concurrency": 64}]
        for document, expected in (
            ({"engines": {first: {"max_num_seqs": 64, "profile": measured}}}, [rerun]),
            ({"engines": {first: {"max_num_seqs": 16, "profile": measured}}}, []),
            ({"engines": {first: {"profile": measured}}}, []),
            # Evidence for another measurement of the engine says nothing about this row.
            ({"engines": {first: {"max_num_seqs": 64, "profile": other}}}, []),
            # Decode seats stop at the profiled maximum whatever stopped the sweep, so a sweep
            # bound by the KV cache warns too, with the remedy for that cause.
            (
                {
                    "engines": {
                        first: {
                            "max_num_seqs": 64,
                            "profile": measured,
                            "decode_skipped": skipped,
                        }
                    }
                },
                [kv_bound],
            ),
        ):
            with self.subTest(document=document):
                samples.write_text(json.dumps(document))
                report = Report()
                with redirect_stdout(io.StringIO()):
                    gate_profile(self.cfg, report)
                self.assertEqual(report.failed, [])
                self.assertEqual(report.warnings, expected)

    def test_profile_gate_names_the_kv_cache_of_a_default_limit_engine(self):
        """A 256-sequence engine whose KV cache holds 88 streams warns with the KV remedy."""
        first = self.cfg.engines[0].iid
        row = profile(first, decode_max_requests=88, kv_capacity_tokens=967_728)
        store = ProfileStore(self.cfg.profiles_path)
        store.put(row)
        for spec in self.cfg.engines[1:]:
            store.put(profile(spec.iid))
        skipped = [{"input_tokens": 8192, "concurrency": 256}]
        self.cfg.profiles_path.with_suffix(".samples.json").write_text(
            json.dumps(
                {
                    "engines": {
                        first: {
                            "max_num_seqs": 256,
                            "profile": asdict(row),
                            "decode_skipped": skipped,
                        }
                    }
                }
            )
        )
        report = Report()
        with redirect_stdout(io.StringIO()):
            gate_profile(self.cfg, report)
        self.assertEqual(
            report.warnings,
            [
                f"{first} profile measures decode up to 88 requests and its limits file allows "
                "256; its sweep skipped cohorts that exceed its 967728 KV tokens; pass shorter "
                "--decode-input-lens, or lower the engine's sequence limit and regenerate the "
                "limits file, then re-run narwhal-profile with --limits"
            ],
        )

    def test_profile_gate_reads_the_limit_of_the_merged_source_that_measured_the_row(self):
        store = ProfileStore(self.cfg.profiles_path)
        for spec in self.cfg.engines:
            store.put(profile(spec.iid))
        samples = self.cfg.profiles_path.with_suffix(".samples.json")
        first = self.cfg.engines[0].iid
        measured = asdict(profile(first))
        measuring = samples.with_name("measuring.samples.json")
        measuring.write_text(
            json.dumps({"engines": {first: {"max_num_seqs": 64, "profile": measured}}})
        )
        # A later source holds a failed run of the same engine, which carries no profile.
        failed = samples.with_name("failed.samples.json")
        failed.write_text(json.dumps({"engines": {first: {"max_num_seqs": 16, "error": "x"}}}))

        def source(path):
            return {"samples": str(path), "samples_sha256": sha256(path.read_bytes()).hexdigest()}

        for sources, warned in (
            ([source(measuring), source(failed)], True),
            ([source(failed)], False),
            # Malformed and self-referencing sources are read as far as they go.
            (7, False),
            ([{"samples": str(samples)}, source(measuring)], True),
            # A source that changed after the merge is not read.
            ([{**source(measuring), "samples_sha256": "0" * 64}], False),
        ):
            with self.subTest(sources=sources):
                samples.write_text(json.dumps({"method_version": 3, "sources": sources}))
                report = Report()
                with redirect_stdout(io.StringIO()):
                    gate_profile(self.cfg, report)
                self.assertEqual(report.failed, [])
                self.assertEqual(len(report.warnings), 1 if warned else 0)

    def test_profile_gate_reads_merged_sources_from_another_working_directory(self):
        """A merged sidecar finds its sources next to the merged store, wherever preflight runs."""
        root = self.cfg.profiles_path.parent
        first = self.cfg.engines[0].iid
        rows = [profile(spec.iid) for spec in self.cfg.engines]
        measured = root / "runs" / "measured.json"
        store = ProfileStore(measured, load=False)
        for row in rows:
            store.put(row)
        sidecar = measured.with_suffix(".samples.json")
        sidecar.write_text(
            json.dumps(
                {
                    "engines": {
                        row.iid: {
                            "profile": asdict(row),
                            "max_num_seqs": 64 if row.iid == first else 16,
                        }
                        for row in rows
                    }
                }
            )
        )
        with chdir(root):
            merge_profiles(
                [Path("runs/measured.json")],
                Path("runs/merged.json"),
                {spec.iid for spec in self.cfg.engines},
            )
        merged = root / "runs" / "merged.json"
        sources = json.loads(merged.with_suffix(".samples.json").read_text())["sources"]
        self.assertEqual(sources[0]["samples"], "measured.samples.json")
        self.cfg.profiles_path = merged
        warning = (
            f"{first} profile measures decode up to 16 requests and its limits file allows 64; "
            "re-run narwhal-profile with --limits"
        )
        elsewhere = tempfile.TemporaryDirectory()
        self.addCleanup(elsewhere.cleanup)
        report = Report()
        with chdir(elsewhere.name):
            gate_profile(self.cfg, report)
        self.assertEqual(report.warnings, [warning])
        # A sidecar whose merge recorded no paths from the merged store names its sources from the
        # directory the merge ran in.
        merged.with_suffix(".samples.json").write_text(
            json.dumps(
                {
                    "sources": [
                        {
                            "samples": "runs/measured.samples.json",
                            "samples_sha256": sha256(sidecar.read_bytes()).hexdigest(),
                        }
                    ]
                }
            )
        )
        report = Report()
        with chdir(root):
            gate_profile(self.cfg, report)
        self.assertEqual(report.warnings, [warning])

    async def test_profile_generation_gate_warns_below_the_attested_sequence_limit(self):
        digest = "sha256:" + "0" * 64
        row = profile("e0", generation_digest=digest)
        store = ProfileStore(self.cfg.profiles_path, load=False)
        store.put(row)
        samples = self.cfg.profiles_path.with_suffix(".samples.json")
        attestation = {"launch": {"args": ["--max-num-seqs", "64"]}}
        below = "e0 profile measures decode up to 16 requests and its attested launch allows 64; "
        rerun = below + "re-run narwhal-profile with --limits"
        kv_bound = (
            below + "its sweep skipped cohorts that exceed its 100000 KV tokens; pass shorter "
            "--decode-input-lens, or lower the engine's sequence limit and regenerate the limits "
            "file, then re-run narwhal-profile with --limits"
        )
        unknown = (
            below + "re-run narwhal-profile with --limits, and with shorter --decode-input-lens "
            "if its KV cache holds fewer streams"
        )
        stale = (
            below + "the limits file runs/limits.json records 32; regenerate that file and re-run "
            "narwhal-profile with --limits"
        )
        unnamed = (
            below + "the limits file it was profiled with records 32; regenerate that file and "
            "re-run narwhal-profile with --limits"
        )
        skipped = [{"input_tokens": 8192, "concurrency": 64}]
        other = asdict(replace(row, tpot_slope=1))
        for document, expected in (
            # Profiled without --limits: the sidecar records no limit.
            ({"engines": {"e0": {"profile": asdict(row)}}}, [rerun]),
            # Profiled without --limits, and the KV cache bounded the sweep.
            ({"engines": {"e0": {"profile": asdict(row), "decode_skipped": skipped}}}, [kv_bound]),
            # No evidence measured this row, so the cause is unknown.
            ({"engines": {"e0": {"profile": other}}}, [unknown]),
            # The limits file already set this bound, and the profile gate reports it.
            ({"engines": {"e0": {"max_num_seqs": 64, "profile": asdict(row)}}}, []),
            # A limits file below the attested limit is stale, whatever bounded the sweep.
            (
                {
                    "engines": {
                        "e0": {
                            "max_num_seqs": 32,
                            "limits_path": "runs/limits.json",
                            "profile": asdict(row),
                            "decode_skipped": skipped,
                        }
                    }
                },
                [stale],
            ),
            # A sidecar with no limits file path.
            ({"engines": {"e0": {"max_num_seqs": 32, "profile": asdict(row)}}}, [unnamed]),
        ):
            with self.subTest(document=document):
                samples.write_text(json.dumps(document))
                with patch.object(
                    profiles,
                    "read_generation",
                    new=AsyncMock(return_value=GenerationEvidence(digest, attestation, 100.0)),
                ):
                    report = Report()
                    with redirect_stdout(io.StringIO()):
                        await profiles.gate_profile_generation(self.cfg, store, {"e0"}, report)
                self.assertEqual(report.failed, [])
                self.assertEqual(report.warnings, expected)
        samples.write_text(json.dumps({"engines": {"e0": {"profile": asdict(row)}}}))
        for live, cfg, failed in (
            # An engine that fails the generation check gets a new profile, not this warning.
            ("other", self.cfg, True),
            # Without an engine contract the router seats engines without an attested limit.
            (digest, replace(self.cfg, engine_contract=None), False),
        ):
            with self.subTest(live=live, contract=cfg.engine_contract is not None):
                with patch.object(
                    profiles,
                    "read_generation",
                    new=AsyncMock(return_value=GenerationEvidence(live, attestation, 100.0)),
                ):
                    report = Report()
                    with redirect_stdout(io.StringIO()):
                        await profiles.gate_profile_generation(cfg, store, {"e0"}, report)
                self.assertEqual(bool(report.failed), failed)
                self.assertEqual(report.warnings, [])

    def test_profile_gate_names_an_unmeasured_gpu_group_split(self):
        allocation = SharedDeviceAllocation("gpu", "GPU-0", 0.4, 0.3)
        self.cfg.engines = [replace(spec, shared_device=allocation) for spec in self.cfg.engines]
        store = ProfileStore(self.cfg.profiles_path, load=False)
        for spec in self.cfg.engines:
            store.put(
                replace(
                    profile(spec.iid),
                    colocated_group="gpu",
                    colocated_target_role=spec.role.value,
                    colocated_prefill_engines=2,
                    colocated_decode_engines=2,
                    colocated_prefill_rps=1.0,
                    colocated_decode_rps=1.0,
                )
            )
        report = Report()
        with redirect_stdout(io.StringIO()):
            gate_profile(self.cfg, report)
        self.assertEqual(
            report.failed,
            [
                f"{spec.iid} has no profile for its GPU group split of 1 prefill and 1 decode "
                "engines; profile that split with narwhal-profile --colocated"
                for spec in self.cfg.engines
            ],
        )

    async def test_stale_candidate_role_profile_fails_generation_gate(self):
        live_digest = "sha256:" + "a" * 64
        stale_digest = "sha256:" + "b" * 64
        base = replace(
            profile("e0"),
            generation_digest=live_digest,
            colocated_group="gpu",
            colocated_target_role="prefill",
            colocated_prefill_engines=1,
            colocated_decode_engines=2,
            colocated_prefill_rps=1.0,
            colocated_decode_rps=2.0,
        )
        store = ProfileStore(self.cfg.profiles_path, load=False)
        store.put(base)
        store.put(
            replace(
                base,
                generation_digest=stale_digest,
                colocated_prefill_engines=2,
                colocated_decode_engines=1,
            )
        )
        with patch.object(
            profiles,
            "read_generation",
            new=AsyncMock(return_value=GenerationEvidence(live_digest, {}, 100.0)),
        ):
            report = Report()
            unsafe = await profiles.gate_profile_generation(self.cfg, store, {"e0"}, report)
        self.assertEqual(unsafe, {"e0"})
        self.assertTrue(any("profile generation differs" in failure for failure in report.failed))

    def test_slo_gate_rejects_targets_below_profile_floors(self):
        store = ProfileStore(self.cfg.profiles_path)
        for slo in (replace(self.cfg.slo, tpot_s=0.001), replace(self.cfg.slo, ttft_s=0.001)):
            report = Report()
            gate_slo(replace(self.cfg, slo=slo), store, report)
            self.assertEqual(len(report.failed), 2)

    def test_slo_gate_prices_the_measured_request_and_kv_minimum(self):
        self.cfg.slo = replace(self.cfg.slo, tpot_s=0.5)
        store = ProfileStore(self.cfg.profiles_path)
        for request_slope, token_slope, minimum_requests, minimum_tokens, passes in (
            (1.0, 0.000001, 1, 1, False),
            (0.1, 0.000001, 8, 1, False),
            (0.0, 0.00001, 1, 100_000, False),
            (0.0, 0.000001, 1, 100_000, True),
            (0.0, 0.000001, 1, 1, True),
            (0.1, 0.000001, 2, 1, True),
        ):
            with self.subTest(request_slope=request_slope, minimum_requests=minimum_requests):
                for spec in self.cfg.engines:
                    store.put(
                        profile(
                            spec.iid,
                            tpot_request_slope=request_slope,
                            tpot_slope=token_slope,
                            decode_min_requests=minimum_requests,
                            decode_min_kv_tokens=minimum_tokens,
                        )
                    )
                report = Report()
                output = io.StringIO()
                with redirect_stdout(output):
                    gate_slo(self.cfg, store, report)
                if passes:
                    self.assertEqual(report.failed, [])
                    self.assertIn(f"across {minimum_requests} requests", output.getvalue())
                else:
                    self.assertEqual(len(report.failed), 2)
                    self.assertIn(f"at {minimum_requests} requests", report.failed[0])

    def test_slo_capacity_and_profile_equation_include_the_request_coefficient(self):
        store = ProfileStore(self.cfg.profiles_path)
        for spec in self.cfg.engines:
            store.put(profile(spec.iid, tpot_request_slope=0.01, tpot_slope=0.0001))
        self.cfg.slo = replace(self.cfg.slo, tpot_s=0.5)
        output = io.StringIO()
        report = Report()
        with redirect_stdout(output):
            gate_profile(self.cfg, report)
            gate_slo(self.cfg, store, report)
        self.assertEqual(report.failed, [])
        self.assertIn("tpot=1.00e-02q+1.00e-04b+0.0010", output.getvalue())
        self.assertIn("4890 batch tokens across 1 requests", output.getvalue())

    def test_slo_gate_fits_the_deadline_longest_prefill_and_router_overhead_in_the_ttft(self):
        store = ProfileStore(self.cfg.profiles_path)
        self.cfg.slo = replace(self.cfg.slo, tpot_s=0.5)
        first, second = (spec.iid for spec in self.cfg.engines)
        # The first engine is the fastest. The budget must price the slowest, the second.
        store.put(profile(first))
        store.put(profile(second, ttft_c=0.5))
        slow = store.get(second).prefill_time(8192)
        fast = store.get(first).prefill_time(8192)
        self.assertGreater(slow, fast + 0.4)
        self.assertGreater(slow, store.get(second).prefill_time(256))
        calibration = CalibrationCheck("measured", longest_input_tokens=8192)
        self.cfg.first_token_timeout_s = 1.0
        fits = 1.0 + slow + 0.25
        cases = (
            (fits + 0.001, 0.25, True),
            (fits + 0.001, 0.5, False),
            # Enough for the fastest engine's prefill, too little for the slowest one's.
            (fits - 0.01, 0.25, False),
        )
        for ttft, overhead, passes in cases:
            with self.subTest(ttft=ttft, overhead=overhead):
                self.cfg.slo = replace(self.cfg.slo, ttft_s=ttft, router_overhead_s=overhead)
                report = Report()
                output = io.StringIO()
                with redirect_stdout(output):
                    gate_slo(self.cfg, store, report, calibration)
                budget = (
                    f"first-token deadline 1.000s + {second} prefill of 8192 tokens "
                    f"{slow:.3f}s + router overhead {overhead:.3f}s"
                )
                if passes:
                    self.assertEqual(report.failed, [])
                    self.assertIn(budget, output.getvalue())
                else:
                    self.assertEqual(len(report.failed), 1)
                    self.assertIn(budget, report.failed[0])
                    self.assertIn(f"exceeds slo.ttft_s {ttft:.3f}s", report.failed[0])

    def test_slo_gate_skips_the_first_token_budget_without_a_usable_calibration(self):
        store = ProfileStore(self.cfg.profiles_path)
        self.cfg.slo = replace(self.cfg.slo, tpot_s=0.5, router_overhead_s=100.0)
        for spec in self.cfg.engines:
            store.put(profile(spec.iid))
        for calibration in (None, CalibrationCheck("uncalibrated"), CalibrationCheck("rejected")):
            report = Report()
            gate_slo(self.cfg, store, report, calibration)
            self.assertEqual(report.failed, [])

    def test_slo_gate_accepts_a_flat_profile_at_the_measured_boundary(self):
        store = ProfileStore(self.cfg.profiles_path)
        self.cfg.slo = replace(self.cfg.slo, tpot_s=0.5)
        for spec in self.cfg.engines:
            store.put(profile(spec.iid, tpot_slope=0, tpot_request_slope=0, tpot_intercept=0.5))
        report = Report()
        gate_slo(self.cfg, store, report)
        self.assertEqual(report.failed, [])
