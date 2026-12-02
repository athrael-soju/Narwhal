import json
from contextlib import ExitStack
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

import httpx

from narwhal.backends import EngineBackend
from narwhal.backends.vllm import VllmDialect
from narwhal.diagnostics.check import engines as engine_gates
from narwhal.diagnostics.check import preflight
from narwhal.diagnostics.check.engines import (
    gate_contract,
    gate_model,
    gate_pace,
    gate_reach,
    gate_tokenize,
)
from narwhal.diagnostics.check.report import Report
from narwhal.engines.attestation import AttestationDocument, EngineIdentity, make_attestation
from narwhal.profiling.store import ProfileStore
from narwhal.types import Role
from tests.diagnostics.preflight_case import PreflightCase
from tests.fixtures import profile


class PreflightTests(PreflightCase):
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
