"""Preflight calibration gate and preflight activity reports."""

import io
import json
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from narwhal.diagnostics.check import engines as engine_gates
from narwhal.diagnostics.check import preflight, profiles
from narwhal.diagnostics.check.report import Report
from narwhal.engines.attestation import AttestationDocument, EngineIdentity, make_attestation
from narwhal.observability.tools import ToolActivity
from narwhal.profiling.generation import read_generation
from narwhal.profiling.store import ProfileStore
from tests.diagnostics.preflight_case import PreflightCase
from tests.fixtures import calibration_document

UNCALIBRATED = (
    "first-token deadline has no calibration evidence; run narwhal-check "
    "--calibrate-first-token and set engine.first_token_calibration_path"
)


class PreflightTests(PreflightCase):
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
