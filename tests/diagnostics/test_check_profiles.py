"""Preflight profile and SLO gates."""

import io
import json
import tempfile
from contextlib import chdir, redirect_stdout
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock, patch

from narwhal.config.model import SharedDeviceAllocation
from narwhal.diagnostics.check import profiles
from narwhal.diagnostics.check.profiles import gate_profile, gate_slo
from narwhal.diagnostics.check.report import Report
from narwhal.engines.validation import pairs_of
from narwhal.profiling.calibration import CalibrationCheck
from narwhal.profiling.generation import GenerationEvidence
from narwhal.profiling.probe.offline import merge_profiles
from narwhal.profiling.store import ProfileStore
from tests.diagnostics.preflight_case import PreflightCase
from tests.fixtures import profile


class PreflightTests(PreflightCase):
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
            ({"engines": {first: {"max_num_seqs": 64, "profile": other}}}, []),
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
        failed = samples.with_name("failed.samples.json")
        failed.write_text(json.dumps({"engines": {first: {"max_num_seqs": 16, "error": "x"}}}))

        def source(path):
            return {"samples": str(path), "samples_sha256": sha256(path.read_bytes()).hexdigest()}

        for sources, warned in (
            ([source(measuring), source(failed)], True),
            ([source(failed)], False),
            (7, False),
            ([{"samples": str(samples)}, source(measuring)], True),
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
            ({"engines": {"e0": {"profile": asdict(row)}}}, [rerun]),
            ({"engines": {"e0": {"profile": asdict(row), "decode_skipped": skipped}}}, [kv_bound]),
            ({"engines": {"e0": {"profile": other}}}, [unknown]),
            ({"engines": {"e0": {"max_num_seqs": 64, "profile": asdict(row)}}}, []),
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
            ("other", self.cfg, True),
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
