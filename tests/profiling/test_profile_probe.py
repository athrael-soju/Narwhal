import asyncio
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from narwhal.profiling.model import CACHED_PROFILE_FIELDS
from narwhal.profiling.probe import cli as profile_cli
from narwhal.profiling.probe import fleet as fleet_probe
from narwhal.profiling.probe import neighbours as neighbours_probe
from narwhal.profiling.probe.neighbours import ColocatedWorkload, NeighbourLoad
from narwhal.profiling.probe.offline import merge_profiles
from narwhal.profiling.probe.sweep import Sweep
from narwhal.profiling.store import ProfileStore
from narwhal.types import Role
from tests.fixtures import fleet, profile
from tests.profiling.probe_stores import DIALECT, measured_store


class PoolSizeTests(unittest.TestCase):
    def test_a_paired_cohort_gets_a_connection_for_each_leg(self):
        sweep = Sweep(decode_concurrency=(1, 4, 16, 48))
        self.assertEqual(fleet_probe._pool_size(sweep, 1, 8, paired=False), 56)
        self.assertEqual(fleet_probe._pool_size(sweep, 1, 8, paired=True), 104)

    def test_a_colocated_run_holds_one_cohort_at_a_time(self):
        sweep = Sweep(decode_concurrency=(1, 4, 16, 48))
        engines = [SimpleNamespace(iid=f"e{i}") for i in range(4)]
        lanes = fleet_probe._profile_lanes(engines, colocated=True)
        self.assertEqual(len(lanes), 1)
        self.assertEqual(
            fleet_probe._pool_size(
                sweep,
                len(lanes),
                len(engines),
                paired=False,
                limits={engine.iid: 64 for engine in engines},
                targets=engines,
            ),
            64 + 4,
        )

    def test_a_cohort_at_an_engine_limit_gets_a_connection_for_each_stream(self):
        sweep = Sweep(decode_concurrency=(1, 4, 16, 48))
        engines = [SimpleNamespace(iid=iid) for iid in ("e0", "e1")]
        for limits, paired, lanes, expected in (
            ({"e0": 64, "e1": 64}, False, 1, 64 + 8),
            ({"e0": 64, "e1": 64}, False, 8, 64 * 8 + 8),
            ({"e0": 256, "e1": 256}, True, 1, 256 * 2 + 8),
            ({"e0": 32, "e1": 32}, False, 1, 48 + 8),
            ({"e0": 16, "e1": 128}, False, 1, 128 + 8),
        ):
            with self.subTest(limits=limits, paired=paired, lanes=lanes):
                self.assertEqual(
                    fleet_probe._pool_size(
                        sweep, lanes, 8, paired=paired, limits=limits, targets=engines
                    ),
                    expected,
                )
        self.assertEqual(
            fleet_probe._pool_size(
                sweep, 1, 8, paired=False, limits={"e0": 32, "e1": 128}, targets=engines[:1]
            ),
            48 + 8,
        )


class ProfileProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_colocated_sizing_uses_observation_timeout(self):
        timeouts = []

        async def answer(request):
            self.assertEqual(request.url.path, "/tokenize")
            timeouts.append(request.extensions["timeout"])
            return httpx.Response(200, json={"count": 32, "max_model_len": 32})

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            load = NeighbourLoad(
                client,
                [("p", "http://prefill", Role.PREFILL)],
                "stub",
                DIALECT,
                3.8,
                ColocatedWorkload(100, 100, 32, 32, 8),
                observation_timeout_s=75.0,
            )
            with self.assertRaisesRegex(ValueError, "exceeds max_model_len"):
                await load.start()
        self.assertEqual(len(timeouts), 2)
        for timeout in timeouts:
            self.assertEqual(set(timeout.values()), {75.0})

    async def test_colocated_load_records_completed_peer_traffic(self):
        calls = []

        async def answer(request):
            if request.url.path == "/v1/completions":
                calls.append(request.url.host)
                body = json.loads(request.content)
                return httpx.Response(
                    200, json={"usage": {"completion_tokens": body["max_tokens"]}}
                )
            raise AssertionError(request.url.path)

        workload = ColocatedWorkload(40.0, 40.0, 256, 512, 8)
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            load = NeighbourLoad(
                client,
                [("p", "http://prefill", Role.PREFILL), ("d", "http://decode", Role.DECODE)],
                "stub",
                DIALECT,
                3.8,
                workload,
            )
            with (
                patch.object(
                    neighbours_probe, "make_prompt", AsyncMock(return_value=("prompt", 32))
                ),
                patch.object(
                    neighbours_probe, "engine_context_limit", AsyncMock(return_value=4096)
                ),
            ):
                await load.start()
            await asyncio.sleep(0.08)
            measured = await load.stop()
        self.assertIn("prefill", calls)
        self.assertIn("decode", calls)
        self.assertGreater(measured["prefill_rps"], 0)
        self.assertGreater(measured["decode_rps"], 0)
        self.assertLess(measured["completed_prefill"] + measured["completed_decode"], len(calls))
        for iid in ("p", "d"):
            self.assertGreater(measured["peers"][iid]["completed"], 0)
            self.assertGreater(measured["peers"][iid]["rps"], 0)
            self.assertIsNone(measured["peers"][iid]["error"])

    async def test_colocated_load_requires_completions_from_each_same_role_peer(self):
        good_completed = asyncio.Event()

        async def answer(request):
            if request.url.host == "stalled":
                await asyncio.Event().wait()
            good_completed.set()
            return httpx.Response(200, json={"usage": {"completion_tokens": 8}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            load = NeighbourLoad(
                client,
                [("d1", "http://good", Role.DECODE), ("d2", "http://stalled", Role.DECODE)],
                "stub",
                DIALECT,
                3.8,
                ColocatedWorkload(100, 100, 32, 32, 8),
            )
            with (
                patch.object(
                    neighbours_probe, "make_prompt", AsyncMock(return_value=("prompt", 32))
                ),
                patch.object(
                    neighbours_probe, "engine_context_limit", AsyncMock(return_value=4096)
                ),
            ):
                await load.start()
            good_completed.clear()
            await asyncio.wait_for(good_completed.wait(), timeout=1)
            with self.assertRaisesRegex(RuntimeError, "d2: completed 0 requests"):
                await load.stop()
        measured = load.evidence()
        self.assertGreater(measured["peers"]["d1"]["completed"], 0)
        self.assertEqual(measured["peers"]["d2"]["completed"], 0)
        self.assertIn("completed 0 requests", measured["peers"]["d2"]["error"])
        self.assertTrue(all(task.done() for task in load.tasks))

    async def test_colocated_load_retains_a_peer_task_exception(self):
        fail = False
        failed = asyncio.Event()

        async def answer(request):
            if fail and request.url.host == "failing":
                failed.set()
                return httpx.Response(200, json=[])
            return httpx.Response(200, json={"usage": {"completion_tokens": 8}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            load = NeighbourLoad(
                client,
                [("d1", "http://good", Role.DECODE), ("d2", "http://failing", Role.DECODE)],
                "stub",
                DIALECT,
                3.8,
                ColocatedWorkload(100, 100, 32, 32, 8),
            )
            with (
                patch.object(
                    neighbours_probe, "make_prompt", AsyncMock(return_value=("prompt", 32))
                ),
                patch.object(
                    neighbours_probe, "engine_context_limit", AsyncMock(return_value=4096)
                ),
            ):
                await load.start()
            await asyncio.sleep(0.02)
            fail = True
            await asyncio.wait_for(failed.wait(), timeout=1)
            with self.assertRaisesRegex(RuntimeError, "d2: AttributeError"):
                await load.stop()
        measured = load.evidence()
        self.assertGreater(measured["peers"]["d2"]["completed"], 0)
        self.assertIn("AttributeError", measured["peers"]["d2"]["error"])

    async def test_merge_keeps_both_measured_role_mixes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sources = [root / "one.json", root / "two.json"]
            for path, mix in zip(sources, ((1, 2), (2, 1)), strict=True):
                row = replace(
                    profile("e0"),
                    colocated_group="gpu-0",
                    colocated_target_role="prefill",
                    colocated_prefill_engines=mix[0],
                    colocated_decode_engines=mix[1],
                    colocated_prefill_rps=1.0,
                    colocated_decode_rps=1.0,
                )
                ProfileStore(path, load=False).put(row)
                path.with_suffix(".samples.json").write_text(
                    json.dumps({"engines": {"e0": {"profile": asdict(row)}}})
                )
            output = root / "merged.json"
            self.assertEqual(merge_profiles(sources, output, {"e0"}), 0)
            merged = ProfileStore(output)
            merged.bind_role_mix({"e0": "gpu-0"}, lambda group: (1, 2), lambda iid: Role.PREFILL)
            self.assertEqual(merged.profiles_for_split(["e0"], 1, 2)[0].colocated_group, "gpu-0")
            self.assertEqual(merged.profiles_for_split(["e0"], 2, 1)[0].colocated_group, "gpu-0")
            self.assertEqual(len(merged.all_profiles()), 2)

    async def test_merge_accepts_evidence_saved_before_optional_profile_fields(self):
        newer = ("ttft_block_tokens", "ttft_split", *CACHED_PROFILE_FIELDS)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sources = [root / "one.json", root / "two.json"]
            rows = []
            for path, mix in zip(sources, ((1, 2), (2, 1)), strict=True):
                row = replace(
                    profile("e0"),
                    colocated_group="gpu-0",
                    colocated_target_role="prefill",
                    colocated_prefill_engines=mix[0],
                    colocated_decode_engines=mix[1],
                    colocated_prefill_rps=1.0,
                    colocated_decode_rps=1.0,
                )
                rows.append(row)
                ProfileStore(path, load=False).put(row)
                saved = {k: v for k, v in asdict(row).items() if k not in newer}
                path.with_suffix(".samples.json").write_text(
                    json.dumps({"engines": {"e0": {"profile": saved}}})
                )
            self.assertEqual(merge_profiles(sources, root / "merged.json", {"e0"}), 0)
            stale = {**asdict(rows[0]), "ttft_c": rows[0].ttft_c + 1.0}
            sources[0].with_suffix(".samples.json").write_text(
                json.dumps({"engines": {"e0": {"profile": stale}}})
            )
            with self.assertRaisesRegex(ValueError, "lacks matching measurement evidence"):
                merge_profiles(sources, root / "again.json", {"e0"})

    async def test_merge_replaces_a_remeasured_engine_and_keeps_the_others(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            fresh = replace(profile("e3"), ttft_c=profile("e3").ttft_c + 1.0)
            base = measured_store(root / "base.json", [profile("e0"), profile("e3")])
            update = measured_store(root / "e3.json", [fresh])
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(merge_profiles([base, update], root / "one.json", {"e0", "e3"}), 0)
            self.assertIn(f"e3: {update} replaces the profile from {base}", output.getvalue())
            merged = ProfileStore(root / "one.json")
            self.assertEqual((merged.get("e0"), merged.get("e3")), (profile("e0"), fresh))
            again = replace(profile("e0"), ttft_c=profile("e0").ttft_c + 2.0)
            later = measured_store(root / "e0.json", [again])
            with redirect_stdout(io.StringIO()):
                merge_profiles([root / "one.json", later], root / "two.json", {"e0", "e3"})
            merged = ProfileStore(root / "two.json")
            self.assertEqual((merged.get("e0"), merged.get("e3")), (again, fresh))

    async def test_merge_leaves_out_engines_outside_the_fleet(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            rows = [profile("e0"), profile("e3"), profile("e4")]
            base = measured_store(root / "base.json", rows)
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(merge_profiles([base], root / "out.json", {"e0", "e3"}), 0)
            self.assertIn("left out profiles for engines outside the fleet: e4", output.getvalue())
            self.assertEqual(
                sorted(row.iid for row in ProfileStore(root / "out.json").all_profiles()),
                ["e0", "e3"],
            )

    async def test_merge_refuses_rows_without_their_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            base = measured_store(root / "base.json", [profile("e0"), profile("e3")])
            update = measured_store(root / "e3.json", [profile("e3")])
            update.with_suffix(".samples.json").write_text(json.dumps({"engines": {}}))
            with self.assertRaisesRegex(ValueError, "profile e3 lacks matching measurement"):
                merge_profiles([base, update], root / "out.json", {"e0", "e3"})
            with redirect_stdout(io.StringIO()):
                merge_profiles([base], root / "merged.json", {"e0", "e3"})
            base.with_suffix(".samples.json").write_text(json.dumps({"engines": {}}))
            with self.assertRaisesRegex(ValueError, "merged source sidecar .* changed"):
                merge_profiles([root / "merged.json"], root / "again.json", {"e0", "e3"})

    def test_cli_merges_one_store_and_writes_a_live_sweep_to_out(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cfg = fleet(root)
            fleet_path = root / "fleet.json"
            cfg.save(fleet_path)
            base = measured_store(root / "base.json", [profile("e0"), profile("e3")])
            with redirect_stdout(io.StringIO()):
                code = profile_cli.main(
                    [
                        "--fleet",
                        str(fleet_path),
                        "--merge",
                        str(base),
                        "--out",
                        str(root / "o.json"),
                    ]
                )
            self.assertEqual(code, 0)
            run = AsyncMock(return_value=0)
            with patch.object(profile_cli, "run", new=run):
                code = profile_cli.main(
                    ["--fleet", str(fleet_path), "--only", "e3", "--out", str(root / "e3.json")]
                )
            self.assertEqual(code, 0)
            self.assertEqual(run.call_args.args[0].profiles_path, root / "e3.json")
