"""Profile probe runs: the prefill share, fits, cold probes, lanes and the evidence a run keeps."""

import asyncio
import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from narwhal.backends import load as load_backend
from narwhal.config.model import SharedDeviceAllocation
from narwhal.engines.role_switch import RoleSwitcher
from narwhal.profiling.fitting import fit_prefill_slowdown
from narwhal.profiling.generation import GenerationEvidence
from narwhal.profiling.probe import cli as profile_cli
from narwhal.profiling.probe import decode as decode_probe
from narwhal.profiling.probe import fleet as fleet_probe
from narwhal.profiling.probe import instance as instance_probe
from narwhal.profiling.probe import neighbours as neighbours_probe
from narwhal.profiling.probe import prefill as prefill_probe
from narwhal.profiling.probe.instance import profile_instance
from narwhal.profiling.probe.neighbours import ColocatedWorkload, NeighbourLoad
from narwhal.profiling.probe.offline import refit_saved_prefill
from narwhal.profiling.probe.pairing import PairedTransport
from narwhal.profiling.probe.prefill import probe_prefill
from narwhal.profiling.store import ProfileStore
from narwhal.types import Role
from tests.fixtures import fleet, profile
from tests.profiling.fixtures import patched_profile_sweeps
from tests.profiling.probe_stores import DIALECT, MeasuredStream, token
from tests.wire import routed

VLLM_METRICS = load_backend("vllm").metrics


class ProfileProbeTests(unittest.IsolatedAsyncioTestCase):
    def test_the_prefill_share_cohort_holds_half_the_requests_at_the_middle_kv_size(self):
        row = profile(decode_min_kv_tokens=1000, decode_max_kv_tokens=99_000)
        self.assertEqual(decode_probe.share_cohort(row), (8, 3125, 3125))
        self.assertEqual(decode_probe.share_cohort(row, max_model_len=4096), (8, 2048, 2048))
        with self.assertRaisesRegex(ValueError, "at least 6"):
            decode_probe.share_cohort(replace(row, decode_min_kv_tokens=1, decode_max_kv_tokens=40))

    async def test_prefill_share_step_measures_resident_intervals_beside_poisson_legs(self):
        """A run's stall counts the legs that completed in the full cohort's window."""
        row = profile(ttft_a=0.0, ttft_b=0.001, ttft_c=0.0, decode_max_requests=4)
        legs, active = [], []

        class Legs:
            def __init__(self, client, url, model, prompt, dialect, rate, *, seed, timeout_s):
                self.rate, self.seed, self.sent, self.done = rate, seed, [], []
                legs.append(self)

            async def __aenter__(self):
                inside = [i / self.rate for i in range(round(10 * self.rate))]
                self.sent = [-2.0, *inside]
                self.done = [-1.0, *inside, 1000.0]
                active.append(self)
                return self

            async def __aexit__(self, *exc):
                active.remove(self)

        runs = []

        async def cohort(client, url, model, prompt, input_len, size, tokens, dialect):
            # Each in-window leg costs 0.5 s of prefill, which slows decode by 0.8 s per second of
            # stall. Each stream delivers 1,000 tokens at a 10 ms base interval.
            legs_in = sum(0 <= at < 100 for at in active[0].done) if active else 0
            window = 1000 * 0.01 + 0.8 * 0.5 * legs_in
            runs.append((size, input_len, tokens))
            state = {
                "cohort": size,
                "last_join_at": 0.0,
                "left_at": window,
                "join_delivered": 1,
                "left_delivered": 1 + size * 1000,
                "bundles": 3,
            }
            return [], state

        evidence = []
        with (
            patch.object(decode_probe, "make_prompt", side_effect=lambda *a, **k: ("p", a[3])),
            patch.object(decode_probe, "PrefillLegs", Legs),
            patch.object(decode_probe, "_decode_cohort", side_effect=cohort),
            redirect_stdout(io.StringIO()),
        ):
            measured = await decode_probe.probe_prefill_share(
                None, "http://e", "stub", DIALECT, row, 500, evidence=evidence
            )
        self.assertEqual(runs, [(2, 12_500, 12_500)] * 4)
        self.assertEqual([leg.rate for leg in legs], [0.5, 1.0])
        for (stall, window, interval), expected in zip(
            measured, [(0.0, 10.0, 0.01), (2.5, 12.0, 0.012), (5.0, 14.0, 0.014)], strict=True
        ):
            for value, want in zip((stall, window, interval), expected, strict=True):
                self.assertAlmostEqual(value, want)
        self.assertEqual([row["legs"] for row in evidence], [0, 5, 10])
        self.assertEqual([row["legs_sent"] for row in evidence], [0, 6, 11])
        self.assertEqual({row["bundles"] for row in evidence}, {3})
        slowdown, largest = fit_prefill_slowdown(measured)
        self.assertAlmostEqual(slowdown, 0.8)
        self.assertAlmostEqual(largest, 1 / 3)

    async def test_prefill_legs_raise_a_failed_leg_only_after_a_complete_cohort(self):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(503, text="busy"))
        ) as client:
            legs = decode_probe.PrefillLegs(
                client, "http://e", "stub", "p", DIALECT, 2000.0, seed=0
            )
            with self.assertRaisesRegex(decode_probe.DecodeEngineError, r"prefill leg.*503"):
                async with legs:
                    await asyncio.sleep(0.05)
            self.assertTrue(legs.sent)
            with self.assertRaisesRegex(RuntimeError, "cohort failed"):
                async with legs:
                    await asyncio.sleep(0.05)
                    raise RuntimeError("cohort failed")

    async def test_profile_measures_the_prefill_share_only_with_the_setting(self):
        prefill = [(x, 0.001 * x + 0.01) for x in (1, 10, 100)]
        decode = [
            (r, k, 0.001 * r + 0.000001 * k + 0.01) for r in (1, 4, 16) for k in (100, 1000, 10000)
        ]
        shares = [(0.0, 10.0, 0.02), (2.0, 11.2, 0.0224), (5.0, 13.0, 0.026)]
        for enabled in (False, True):
            evidence = {}
            with (
                self.subTest(enabled=enabled),
                patched_profile_sweeps(prefill, decode, hits=[7, 7, 7]),
                patch.object(
                    instance_probe, "probe_prefill_share", AsyncMock(return_value=shares)
                ) as probe,
            ):
                row = await profile_instance(
                    None,
                    "e",
                    "http://e",
                    "stub",
                    DIALECT,
                    metrics=VLLM_METRICS,
                    evidence=evidence,
                    prefill_on_decode=enabled,
                )
                if not enabled:
                    probe.assert_not_awaited()
                    self.assertIsNone(row.decode_prefill_slowdown)
                    self.assertNotIn("prefill_share", evidence)
                    continue
                self.assertEqual(probe.await_args.args[5], 100)
                self.assertAlmostEqual(row.decode_prefill_slowdown, 0.6)
                self.assertAlmostEqual(row.decode_prefill_max_share, 1 / 3)
                self.assertAlmostEqual(evidence["prefill_share"]["slowdown"], 0.6)

    async def test_a_failed_prefill_share_step_keeps_the_profile_without_the_fit(self):
        prefill = [(x, 0.001 * x + 0.01) for x in (1, 10, 100)]
        decode = [
            (r, k, 0.001 * r + 0.000001 * k + 0.01) for r in (1, 4, 16) for k in (100, 1000, 10000)
        ]
        for failure in (RuntimeError("decode probe incomplete"), httpx.ReadError("lost")):
            evidence = {}
            with (
                self.subTest(failure=type(failure).__name__),
                patched_profile_sweeps(prefill, decode, hits=[7, 7, 7]),
                patch.object(instance_probe, "probe_prefill_share", AsyncMock(side_effect=failure)),
            ):
                row = await profile_instance(
                    None,
                    "e",
                    "http://e",
                    "stub",
                    DIALECT,
                    metrics=VLLM_METRICS,
                    evidence=evidence,
                    prefill_on_decode=True,
                )
            self.assertIsNone(row.decode_prefill_slowdown)
            self.assertEqual(row.decode_max_requests, 16)
            self.assertEqual(evidence["prefill_share"], {"samples": [], "reason": str(failure)})

    async def test_profile_fits_axes_and_retains_raw_evidence(self):
        prefill = [(x, 0.001 * x + 0.01) for x in (1, 10, 100)]
        decode = [
            (r, k, 0.001 * r + 0.000001 * k + 0.01) for r in (1, 4, 16) for k in (100, 1000, 10000)
        ]
        evidence = {}
        with patched_profile_sweeps(prefill, decode, hits=[7, 7, 7]):
            row = await profile_instance(
                None, "e", "http://e", "stub", DIALECT, metrics=VLLM_METRICS, evidence=evidence
            )
        self.assertEqual(evidence["prefix_cache_hit_tokens"], 0)
        self.assertEqual((row.decode_min_requests, row.decode_max_requests), (1, 16))
        self.assertEqual((row.decode_min_kv_tokens, row.decode_max_kv_tokens), (100, 10000))
        self.assertAlmostEqual(row.tpot_request_slope, 0.001)
        self.assertAlmostEqual(row.tpot_slope, 0.000001)
        self.assertAlmostEqual(row.decode_cv_mape, 0)
        self.assertEqual(evidence["prefill_fit_points"], prefill)
        self.assertLess(evidence["prefill_fit_mape"], 0.01)
        self.assertEqual(evidence["decode"], decode)
        self.assertNotIn("decode_skipped", evidence)

    async def test_profile_bounds_decode_by_kv_capacity_and_records_skipped_cells(self):
        prefill = [(x, 0.001 * x + 0.01) for x in (1, 10, 100)]
        decode = [
            (r, k, 0.001 * r + 0.000001 * k + 0.01) for r in (1, 4, 16) for k in (100, 1000, 10000)
        ]
        cell = {"input_tokens": 8192, "concurrency": 256, "kv_tokens": 2, "kv_capacity_tokens": 1}

        async def sweep(*args, skipped, **kwargs):
            skipped.append(cell)
            return decode

        evidence = {}
        with patched_profile_sweeps(prefill, decode, hits=[7, 7, 7], capacity=600_000):
            instance_probe.probe_decode.side_effect = sweep
            row = await profile_instance(
                None, "e", "http://e", "stub", DIALECT, metrics=VLLM_METRICS, evidence=evidence
            )
            self.assertEqual(
                instance_probe.probe_decode.await_args.kwargs["kv_capacity_tokens"], 600_000
            )
        self.assertEqual(row.kv_capacity_tokens, 600_000)
        self.assertEqual(evidence["decode_skipped"], [cell])

    async def test_profile_bounds_decode_requests_by_the_cell_with_the_most_kv(self):
        prefill = [(x, 0.001 * x + 0.01) for x in (1, 10, 100)]
        rows = [(512, c) for c in (1, 4, 16, 48, 256)] + [(8192, c) for c in (1, 4, 16, 48, 58)]
        decode = [(float(c), float(c * n), 0.001 * c + 0.000001 * c * n + 0.01) for n, c in rows]
        with patched_profile_sweeps(prefill, decode, hits=[7, 7, 7], block=16, capacity=600_000):
            row = await profile_instance(
                None, "e", "http://e", "stub", DIALECT, metrics=VLLM_METRICS
            )
            self.assertEqual(instance_probe.probe_decode.await_args.kwargs["block_tokens"], 16)
        self.assertEqual(row.decode_max_requests, 58)
        self.assertEqual(row.decode_max_kv_tokens, 58 * 8192)
        cells = [(4096, 115), (8192, 48), (512, 256)]
        decode = [(float(c), float(c * n), 0.01) for n, c in cells]
        self.assertEqual(instance_probe.covered_decode_requests(decode), 115)

    async def test_cold_profile_rejects_prefix_cache_hits_and_records_missing_counter(self):
        prefill = [(x, 0.001 * x + 0.01) for x in (1, 10, 100)]
        decode = [
            (r, k, 0.001 * r + 0.000001 * k + 0.01) for r in (1, 4, 16) for k in (100, 1000, 10000)
        ]
        for counters, message in (
            ([7, 71], "served 64 prompt tokens"),
            ([None, None, None], None),
            ([7, 3, 3], None),
        ):
            evidence = {}
            with (
                self.subTest(counters=counters),
                patched_profile_sweeps(prefill, decode, hits=counters),
            ):
                if message:
                    with self.assertRaisesRegex(RuntimeError, message):
                        await profile_instance(
                            None,
                            "e",
                            "http://e",
                            "stub",
                            DIALECT,
                            metrics=VLLM_METRICS,
                            evidence=evidence,
                        )
                    self.assertEqual(evidence["prefix_cache_hit_tokens"], 64)
                    instance_probe.probe_decode.assert_not_awaited()
                else:
                    await profile_instance(
                        None,
                        "e",
                        "http://e",
                        "stub",
                        DIALECT,
                        metrics=VLLM_METRICS,
                        evidence=evidence,
                    )
                    self.assertIsNone(evidence["prefix_cache_hit_tokens"])

    async def test_cold_probes_salt_every_request(self):
        bodies = []

        def answer(request):
            body = json.loads(request.content)
            bodies.append(body)
            if body.get("stream"):
                frames = [token(0), token(1), token(2, finish="length"), "[DONE]"]
                return httpx.Response(200, stream=MeasuredStream(frames))
            return httpx.Response(
                200,
                json={
                    "usage": {"prompt_tokens": 4, "completion_tokens": body["max_tokens"]},
                    "choices": [{"finish_reason": "length"}],
                },
            )

        workload = ColocatedWorkload(40.0, 40.0, 4, 4, 3)
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            with (
                patch.object(prefill_probe, "make_prompt", AsyncMock(return_value=("prompt", 4))),
                patch.object(
                    neighbours_probe, "make_prompt", AsyncMock(return_value=("prompt", 4))
                ),
                patch.object(
                    neighbours_probe, "engine_context_limit", AsyncMock(return_value=4096)
                ),
                redirect_stdout(io.StringIO()),
            ):
                await probe_prefill(client, "http://e", "stub", DIALECT, lens=(4,), repeats=3)
                state = {"resident": 0, "requests": 0, "epoch": 0, "cohort": 2}
                await asyncio.gather(
                    *(
                        decode_probe._one_decode_stream(
                            client, "http://e", "stub", "prompt", 4, state, [], DIALECT, tokens=3
                        )
                        for _ in range(2)
                    )
                )
                load = NeighbourLoad(
                    client,
                    [("p", "http://p", Role.PREFILL)],
                    "stub",
                    DIALECT,
                    3.8,
                    workload,
                )
                await load.start()
                await asyncio.sleep(0.06)
                await load.stop()
        self.assertGreater(len(bodies), 6)
        salts = [body.get("cache_salt") for body in bodies]
        self.assertTrue(all(isinstance(salt, str) and len(salt) >= 43 for salt in salts))
        self.assertEqual(len(set(salts)), len(salts))
        self.assertEqual({body["prompt"] for body in bodies}, {"prompt"})

    async def test_run_protects_existing_and_symlink_outputs(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = fleet(Path(folder))
            with self.assertRaises(FileExistsError):
                await fleet_probe.run(cfg, None)
            cfg.profiles_path = Path(folder) / "link.json"
            cfg.profiles_path.symlink_to(Path(folder) / "profiles.json")
            with self.assertRaisesRegex(ValueError, "symlink"):
                await fleet_probe.run(cfg, None, overwrite=True)

    async def test_run_writes_profile_and_measurement_sidecar(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = fleet(Path(folder))
            cfg.profiles_path = Path(folder) / "new.json"
            cfg.serving = replace(cfg.serving, prefill_on_decode=True)
            limits_path = Path(folder) / "profiling-limits.json"
            limits_path.write_text(
                json.dumps(
                    {
                        "schema": "narwhal.profiling-limits",
                        "schema_version": 1,
                        "engines": {engine.iid: 8 for engine in cfg.engines},
                    }
                )
            )
            client = httpx.AsyncClient(
                transport=httpx.MockTransport(lambda request: httpx.Response(200))
            )

            async def measured(client, iid, url, model, dialect, sweep, *args, evidence, **kwargs):
                self.assertEqual(sweep.decode_concurrency, (1, 4, 8))
                self.assertIs(kwargs["prefill_on_decode"], True)
                evidence["prefill"] = [[10, 0.1]]
                return profile(iid)

            with (
                patch.object(httpx, "AsyncClient", return_value=client),
                patch.object(fleet_probe, "engine_context_limit", AsyncMock(return_value=16384)),
                patch.object(
                    fleet_probe,
                    "read_generation",
                    AsyncMock(
                        return_value=GenerationEvidence("sha256:" + "a" * 64, {"engine": {}}, 100.0)
                    ),
                ),
                patch.object(fleet_probe, "profile_instance", side_effect=measured),
                redirect_stdout(io.StringIO()),
            ):
                relative = Path(os.path.relpath(limits_path))
                self.assertEqual(await fleet_probe.run(cfg, {"e0"}, limits_path=relative), 0)
            self.assertEqual(len(ProfileStore(cfg.profiles_path)), 1)
            self.assertEqual(
                ProfileStore(cfg.profiles_path).get("e0").generation_digest,
                "sha256:" + "a" * 64,
            )
            saved = json.loads(cfg.profiles_path.with_suffix(".samples.json").read_text())
            self.assertEqual(saved["engines"]["e0"]["generation_evidence"], {"engine": {}})
            self.assertEqual(saved["engines"]["e0"]["prefill"], [[10, 0.1]])
            self.assertEqual(saved["engines"]["e0"]["max_model_len"], 16384)
            self.assertEqual(saved["engines"]["e0"]["max_num_seqs"], 8)
            self.assertEqual(saved["engines"]["e0"]["limits_path"], str(limits_path.resolve()))
            self.assertEqual(max(saved["engines"]["e0"]["sweep"]["prefill_lens"]), 16300)
            self.assertNotIn("warmup_requests", saved["sweep"])
            self.assertNotIn("warmup_requests", saved["engines"]["e0"]["sweep"])

    async def test_run_rejects_decode_fit_outside_policy(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = fleet(Path(folder))
            cfg.profiles_path = Path(folder) / "unstable.json"
            client = httpx.AsyncClient(
                transport=httpx.MockTransport(lambda request: httpx.Response(200))
            )
            with (
                patch.object(httpx, "AsyncClient", return_value=client),
                patch.object(fleet_probe, "engine_context_limit", AsyncMock(return_value=16384)),
                patch.object(
                    fleet_probe,
                    "read_generation",
                    AsyncMock(
                        return_value=GenerationEvidence("sha256:" + "a" * 64, {"engine": {}}, 100.0)
                    ),
                ),
                patch.object(
                    fleet_probe,
                    "profile_instance",
                    AsyncMock(return_value=replace(profile("e0"), decode_fit_mape=0.5)),
                ),
                redirect_stdout(io.StringIO()),
                self.assertRaisesRegex(RuntimeError, "profile rejected"),
            ):
                await fleet_probe.run(cfg, {"e0"})
            self.assertFalse(cfg.profiles_path.exists())
            saved = json.loads(cfg.profiles_path.with_suffix(".samples.json").read_text())
            self.assertIn("profile rejected", saved["engines"]["e0"]["error"])

    def test_profile_lanes_serialize_shared_devices_and_neighbour_load(self):
        with tempfile.TemporaryDirectory() as folder:
            engines = fleet(Path(folder)).engines
        shared = SharedDeviceAllocation("gpu-0", "uuid", 0.5, 0.1)
        engines[:2] = [replace(spec, shared_device=shared) for spec in engines[:2]]
        lanes = [
            [spec.iid for spec in lane]
            for lane in fleet_probe._profile_lanes(engines, colocated=False)
        ]
        self.assertEqual(lanes[0], [engines[0].iid, engines[1].iid])
        self.assertEqual([len(lane) for lane in lanes[1:]], [1] * (len(engines) - 2))
        colocated = fleet_probe._profile_lanes(engines, colocated=True)
        self.assertEqual(
            [[spec.iid for spec in lane] for lane in colocated], [[s.iid for s in engines]]
        )

    async def test_each_pair_placement_resets_both_engine_caches(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = fleet(Path(folder))
        spec, peer = cfg.engines[0], cfg.engines[1]
        backend = load_backend("sglang")
        dialect = backend.dialect
        calls = []
        status = 200

        async def answer(request):
            calls.append(f"{request.url.port} {request.url.path}")
            return httpx.Response(status, text="pending requests")

        class Switcher(RoleSwitcher):
            requires_idle = True

            async def switch(self, client, url, role, launch=None):
                calls.append(f"{httpx.URL(url).port} {role.value}")

        pairing = PairedTransport(
            httpx.MockTransport(answer), backend.connector("mooncake"), dialect
        )
        serve_as = fleet_probe._pair_roles(cfg, dialect, pairing, Switcher(), spec, peer, {})
        own, other = httpx.URL(spec.url).port, httpx.URL(peer.url).port
        with patch.object(fleet_probe.httpx, "AsyncClient", routed(answer)):
            await serve_as(Role.DECODE)
            self.assertEqual(
                calls,
                [
                    f"{other} prefill",
                    f"{own} decode",
                    f"{own} /flush_cache",
                    f"{other} /flush_cache",
                ],
            )
            status = 400
            with self.assertRaisesRegex(RuntimeError, r"cache reset failed .*\(400\)"):
                await serve_as(Role.PREFILL)

    def test_a_finished_lane_stands_in_at_later_phase_switches(self):
        phases = threading.Barrier(2)
        stand_in = threading.Thread(target=fleet_probe._stand_in, args=(phases,))
        stand_in.start()
        for _ in range(3):
            phases.wait(5)
        phases.abort()
        stand_in.join(5)
        self.assertFalse(stand_in.is_alive())

    def test_paired_profile_lanes_run_disjoint_pairs(self):
        with tempfile.TemporaryDirectory() as folder:
            engines = fleet(Path(folder)).engines
        specs = [replace(engines[0], iid=f"n{i}") for i in range(1, 6)]

        def lanes(targets):
            return [
                [spec.iid for spec in lane]
                for lane in fleet_probe._profile_lanes(targets, colocated=False, paired=True)
            ]

        self.assertEqual(lanes(specs[:4]), [["n1", "n2"], ["n3", "n4"]])
        self.assertEqual(lanes(specs), [["n1", "n2"], ["n3", "n4", "n5"]])
        self.assertEqual(lanes(specs[:1]), [["n1"]])
        pair = lanes(specs[:4])[0]
        lane = [spec for spec in specs if spec.iid in pair]
        self.assertEqual(fleet_probe._lane_peer(lane[0], lane, specs).iid, "n2")
        self.assertEqual(fleet_probe._lane_peer(lane[1], lane, specs).iid, "n1")
        self.assertEqual(fleet_probe._lane_peer(specs[0], specs[:1], specs).iid, "n2")
        shared = SharedDeviceAllocation("gpu-0", "uuid", 0.5, 0.1)
        specs[0] = replace(specs[0], shared_device=shared)
        self.assertEqual(lanes(specs[:4]), [["n1", "n2", "n3", "n4"]])

    async def test_run_profiles_engines_on_separate_devices_concurrently(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = fleet(Path(folder))
            cfg.profiles_path = Path(folder) / "parallel.json"
            client = httpx.AsyncClient(
                transport=httpx.MockTransport(lambda request: httpx.Response(200))
            )
            active = {"now": 0, "peak": 0}

            async def measured(client, iid, url, model, dialect, sweep, *args, evidence, **kwargs):
                active["now"] += 1
                active["peak"] = max(active["peak"], active["now"])
                await asyncio.sleep(0.02)
                active["now"] -= 1
                return profile(iid)

            with (
                patch.object(httpx, "AsyncClient", return_value=client),
                patch.object(fleet_probe, "engine_context_limit", AsyncMock(return_value=16384)),
                patch.object(
                    fleet_probe,
                    "read_generation",
                    AsyncMock(
                        return_value=GenerationEvidence("sha256:" + "a" * 64, {"engine": {}}, 100.0)
                    ),
                ),
                patch.object(fleet_probe, "profile_instance", side_effect=measured),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(await fleet_probe.run(cfg, None), 0)
            self.assertEqual(active["peak"], len(cfg.engines))
            self.assertEqual(len(ProfileStore(cfg.profiles_path)), len(cfg.engines))

    async def test_run_retains_per_peer_evidence_when_a_neighbour_stalls(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = fleet(Path(folder))
            cfg.profiles_path = Path(folder) / "colocated.json"
            allocation = SharedDeviceAllocation("gpu", "uuid", 0.5, 0.1)
            cfg.engines = [replace(spec, shared_device=allocation) for spec in cfg.engines]
            cfg.engines.append(replace(cfg.engines[1], iid="e4", url="http://stalled"))
            completed = asyncio.Event()

            async def answer(request):
                if request.url.path == "/health":
                    return httpx.Response(200)
                if request.url.host == "stalled":
                    await asyncio.Event().wait()
                completed.set()
                return httpx.Response(200, json={"usage": {"completion_tokens": 8}})

            async def measured(*args, **kwargs):
                completed.clear()
                await asyncio.wait_for(completed.wait(), timeout=1)
                return profile("e0")

            client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
            with (
                patch.object(httpx, "AsyncClient", return_value=client),
                patch.object(
                    neighbours_probe, "make_prompt", AsyncMock(return_value=("prompt", 32))
                ),
                patch.object(fleet_probe, "engine_context_limit", AsyncMock(return_value=16384)),
                patch.object(
                    neighbours_probe, "engine_context_limit", AsyncMock(return_value=16384)
                ),
                patch.object(
                    fleet_probe,
                    "read_generation",
                    AsyncMock(return_value=GenerationEvidence("sha256:" + "a" * 64, {}, 100.0)),
                ),
                patch.object(fleet_probe, "profile_instance", side_effect=measured),
                redirect_stdout(io.StringIO()),
                self.assertRaisesRegex(RuntimeError, "e4: completed 0 requests"),
            ):
                await fleet_probe.run(
                    cfg,
                    {"e0"},
                    colocated_workload=ColocatedWorkload(100, 100, 32, 32, 8),
                )
            self.assertFalse(cfg.profiles_path.exists())
            saved = json.loads(cfg.profiles_path.with_suffix(".samples.json").read_text())
            peers = saved["engines"]["e0"]["colocated_load"]["peers"]
            self.assertGreater(peers["e3"]["completed"], 0)
            self.assertEqual(peers["e4"]["completed"], 0)
            self.assertIn("completed 0 requests", peers["e4"]["error"])

    async def test_run_retains_prefill_samples_when_fit_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = fleet(Path(folder))
            cfg.profiles_path = Path(folder) / "new.json"
            lengths = (256, 512, 1024, 2048, 4096)
            bad = [
                (length, 3.0 if length == 1024 else 0.25 + length * 0.0001) for length in lengths
            ]
            client = httpx.AsyncClient(
                transport=httpx.MockTransport(lambda request: httpx.Response(200))
            )
            with (
                patch.object(httpx, "AsyncClient", return_value=client),
                patch.object(fleet_probe, "engine_context_limit", AsyncMock(return_value=16384)),
                patch.object(
                    fleet_probe,
                    "read_generation",
                    AsyncMock(
                        return_value=GenerationEvidence("sha256:" + "a" * 64, {"engine": {}}, 100.0)
                    ),
                ),
                patch.object(instance_probe, "probe_prefill", AsyncMock(return_value=bad)),
                patch.object(instance_probe, "probe_decode", AsyncMock()) as decode,
                redirect_stdout(io.StringIO()),
                self.assertRaisesRegex(RuntimeError, "e0: .*prefill median fit error"),
            ):
                await fleet_probe.run(cfg, {"e0"})
            decode.assert_not_awaited()
            self.assertFalse(cfg.profiles_path.exists())
            saved = json.loads(cfg.profiles_path.with_suffix(".samples.json").read_text())
            self.assertEqual(saved["engines"]["e0"]["prefill"], [list(row) for row in bad])
            self.assertIn("prefill median fit error", saved["engines"]["e0"]["error"])

    async def test_run_discards_fit_when_engine_restarts_during_sweep(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = fleet(Path(folder))
            cfg.profiles_path = Path(folder) / "new.json"
            client = httpx.AsyncClient(
                transport=httpx.MockTransport(lambda request: httpx.Response(200))
            )
            generations = (
                GenerationEvidence("sha256:" + "a" * 64, {"engine": {"start": 100}}, 100.0),
                GenerationEvidence("sha256:" + "b" * 64, {"engine": {"start": 101}}, 101.0),
            )
            with (
                patch.object(httpx, "AsyncClient", return_value=client),
                patch.object(fleet_probe, "engine_context_limit", AsyncMock(return_value=16384)),
                patch.object(
                    fleet_probe, "profile_instance", AsyncMock(return_value=profile("e0"))
                ),
                patch.object(fleet_probe, "read_generation", AsyncMock(side_effect=generations)),
                redirect_stdout(io.StringIO()),
                self.assertRaisesRegex(
                    RuntimeError, "^e0: engine generation changed during profiling"
                ),
            ):
                await fleet_probe.run(cfg, {"e0"})
            self.assertFalse(cfg.profiles_path.exists())
            saved = json.loads(cfg.profiles_path.with_suffix(".samples.json").read_text())
            self.assertIn("generation changed", saved["engines"]["e0"]["error"])

    async def test_a_timeout_records_its_type(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = fleet(Path(folder))
            cfg.profiles_path = Path(folder) / "new.json"
            client = httpx.AsyncClient(
                transport=httpx.MockTransport(lambda request: httpx.Response(200))
            )
            timeout = httpx.ReadTimeout(
                "", request=httpx.Request("POST", "http://e0/v1/completions")
            )
            with (
                patch.object(httpx, "AsyncClient", return_value=client),
                patch.object(fleet_probe, "engine_context_limit", AsyncMock(return_value=16384)),
                patch.object(fleet_probe, "profile_instance", AsyncMock(side_effect=timeout)),
                patch.object(
                    fleet_probe,
                    "read_generation",
                    AsyncMock(
                        return_value=GenerationEvidence(
                            "sha256:" + "a" * 64, {"engine": {"start": 100}}, 100.0
                        )
                    ),
                ),
                redirect_stdout(io.StringIO()),
                self.assertRaises(httpx.ReadTimeout),
            ):
                await fleet_probe.run(cfg, {"e0"})
            saved = json.loads(cfg.profiles_path.with_suffix(".samples.json").read_text())
            self.assertEqual(saved["engines"]["e0"]["error"], "ReadTimeout: ")

    def test_saved_prefill_refit_keeps_the_share_fit_only_with_unchanged_prefill(self):
        share = {"decode_prefill_slowdown": 0.6, "decode_prefill_max_share": 0.4}
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()):
            root = Path(folder)
            raw = [[n, 0.25 + n * 0.0001] for n in (256, 512, 1024, 2048, 4096)]
            saved = profile("e0", generation_digest="sha256:" + "a" * 64, **share)
            record = {
                "engines": {
                    "e0": {"prefill": raw, "profile": asdict(saved), "generation_evidence": {}}
                }
            }
            (root / "saved.samples.json").write_text(json.dumps(record))
            refit_saved_prefill(root / "saved.samples.json", root / "first.json", {"e0"})
            self.assertIsNone(ProfileStore(root / "first.json").get("e0").decode_prefill_slowdown)
            again = json.loads((root / "first.samples.json").read_text())
            again["engines"]["e0"]["profile"].update(share)
            (root / "resaved.samples.json").write_text(json.dumps(again))
            refit_saved_prefill(root / "resaved.samples.json", root / "second.json", {"e0"})
            kept = ProfileStore(root / "second.json").get("e0")
            self.assertEqual(
                (kept.decode_prefill_slowdown, kept.decode_prefill_max_share), (0.6, 0.4)
            )

    def test_saved_prefill_refit_preserves_decode_and_original_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "profiles.samples.json"
            output = root / "profiles-refit.json"
            fleet_path = root / "fleet.json"
            fleet(root).save(fleet_path)
            lengths = (256, 512, 1024, 2048, 4096)
            raw = [
                [length, elapsed]
                for length in lengths
                for elapsed in (
                    0.25 + length * 0.0001,
                    0.25 + length * 0.0001,
                    19.0 if length == 256 else 0.25 + length * 0.0001,
                )
            ]
            original = {
                "method_version": 1,
                "engines": {
                    iid: {
                        "prefill": raw,
                        "profile": asdict(profile(iid, generation_digest="sha256:" + "a" * 64)),
                        "generation_evidence": {"engine": {}},
                    }
                    for iid in ("e0", "e3")
                },
            }
            source.write_text(json.dumps(original))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    profile_cli.main(
                        [
                            "--fleet",
                            str(fleet_path),
                            "--refit-samples",
                            str(source),
                            "--out",
                            str(output),
                        ]
                    ),
                    0,
                )
            self.assertEqual(json.loads(source.read_text()), original)
            saved = ProfileStore(output)
            self.assertEqual(saved.get("e0").tpot_slope, profile("e0").tpot_slope)
            self.assertAlmostEqual(saved.get("e0").ttft_b, 0.0001)
            sidecar = json.loads(output.with_suffix(".samples.json").read_text())
            self.assertEqual(sidecar["method_version"], 2)
            self.assertEqual(sidecar["engines"]["e3"]["prefill"], raw)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                refit_saved_prefill(source, output, {"e0", "e3"})

            legacy = root / "legacy.samples.json"
            legacy_record = json.loads(source.read_text())
            for row in legacy_record["engines"].values():
                row["profile"].pop("generation_digest")
                row.pop("generation_evidence")
            legacy.write_text(json.dumps(legacy_record))
            with self.assertRaisesRegex(ValueError, "e0: saved samples lack generation evidence"):
                refit_saved_prefill(legacy, root / "legacy-refit.json", {"e0", "e3"})

    def test_kv_capacity_uses_the_smallest_reported_rank(self):
        self.assertEqual(
            VLLM_METRICS.kv_capacity(
                'x{kv_cache_size_tokens="1000"} 1\nx{kv_cache_size_tokens="900.0"} 1'
            ),
            900,
        )
        self.assertIsNone(VLLM_METRICS.kv_capacity(""))

    def test_prefix_cache_hits_sum_engine_counters(self):
        metrics = (
            'vllm:prefix_cache_hits_total{engine="0",model_name="m"} 12.0\n'
            'vllm:prefix_cache_hits_created{engine="0",model_name="m"} 1.7e9\n'
            'vllm:prefix_cache_hits_total{engine="1",model_name="m"} 30.0\n'
            'vllm:prefix_cache_queries_total{engine="0",model_name="m"} 99.0\n'
        )
        self.assertEqual(VLLM_METRICS.prefix_cache_hits(metrics), 42)
        self.assertIsNone(VLLM_METRICS.prefix_cache_hits("vllm:num_requests_running 0\n"))
