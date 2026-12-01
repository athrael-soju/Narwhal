import asyncio
import io
import itertools
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from narwhal.backends import load as load_backend
from narwhal.config.model import SharedDeviceAllocation
from narwhal.profiling.fitting import fit_prefill_slowdown
from narwhal.profiling.generation import GenerationEvidence
from narwhal.profiling.model import CACHED_PROFILE_FIELDS
from narwhal.profiling.probe import cli as profile_cli
from narwhal.profiling.probe import decode as decode_probe
from narwhal.profiling.probe import fleet as fleet_probe
from narwhal.profiling.probe import instance as instance_probe
from narwhal.profiling.probe import neighbours as neighbours_probe
from narwhal.profiling.probe import prefill as prefill_probe
from narwhal.profiling.probe.decode import probe_decode
from narwhal.profiling.probe.engine import engine_context_limit, make_prompt
from narwhal.profiling.probe.instance import profile_instance
from narwhal.profiling.probe.neighbours import ColocatedWorkload, NeighbourLoad
from narwhal.profiling.probe.offline import merge_profiles, refit_saved_prefill
from narwhal.profiling.probe.pairing import PairedTransport
from narwhal.profiling.probe.prefill import probe_prefill
from narwhal.profiling.probe.sweep import Sweep, bounded_sweep, load_sequence_limits
from narwhal.profiling.store import ProfileStore
from narwhal.runtime.role_switch import RoleSwitcher
from narwhal.types import Role
from tests.fixtures import fleet, invalid_token_choices, profile
from tests.profiling.fixtures import patched_profile_sweeps
from tests.wire import routed
from tools.measurement.simulated_engine import SimulatedEngine

VLLM_METRICS = load_backend("vllm").metrics
DIALECT = load_backend("vllm").dialect
SGLANG_DIALECT = load_backend("sglang").dialect


def measured_store(path, rows):
    store = ProfileStore(path, load=False)
    for row in rows:
        store.put(row)
    path.with_suffix(".samples.json").write_text(
        json.dumps({"engines": {row.iid: {"profile": asdict(row)} for row in rows}})
    )
    return path


class MeasuredStream(httpx.AsyncByteStream):
    def __init__(self, frames):
        self.frames = frames
        self.now = 0

    async def __aiter__(self):
        for frame in self.frames:
            self.now += 0.25
            if isinstance(frame, Exception):
                raise frame
            payload = frame if isinstance(frame, str) else json.dumps(frame)
            yield f"data: {payload}\n\n".encode()


def token(index, *, finish=None):
    return {"choices": [{"text": "x", "token_ids": [index], "finish_reason": finish}]}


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
            # Evidence from another measurement stops the merge.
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

    async def test_prompt_uses_the_engine_count_after_resizing(self):
        counts = iter((20, 9))
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"count": next(counts)})
            )
        ) as client:
            text, count = await make_prompt(client, "http://e", "stub", 10, DIALECT)
        self.assertEqual(count, 9)
        self.assertEqual(len(text), 50)

    async def test_bounded_prompt_fits_context_with_fixed_prefix_token_cost(self):
        prefix = "0123456789abcdef0123456789abcdef "
        observed_counts = []

        def tokenize(request):
            prompt = json.loads(request.content)["prompt"]
            self.assertTrue(prompt.startswith(prefix))
            count = 20 + (len(prompt) - len(prefix) + 9) // 10
            observed_counts.append(count)
            return httpx.Response(200, json={"count": count})

        async with httpx.AsyncClient(transport=httpx.MockTransport(tokenize)) as client:
            for target in (128, 512, 1020):
                with self.subTest(target=target):
                    observed_counts.clear()
                    text, count = await make_prompt(
                        client,
                        "http://e",
                        "stub",
                        target,
                        DIALECT,
                        prefix=prefix,
                        max_input_tokens=target,
                    )
                    self.assertGreater(observed_counts[1], target)
                    self.assertEqual(count, target)
                    self.assertEqual(count, observed_counts[-1])
                    self.assertTrue(text.startswith(prefix))
                    self.assertLessEqual(count + 4, 1024)

    async def test_bounded_prompt_rejects_prefix_that_cannot_fit(self):
        calls = 0

        def tokenize(request):
            nonlocal calls
            calls += 1
            return httpx.Response(200, json={"count": 20})

        async with httpx.AsyncClient(transport=httpx.MockTransport(tokenize)) as client:
            with self.assertRaisesRegex(RuntimeError, "prefix requires 20 tokens"):
                await make_prompt(
                    client, "http://e", "stub", 8, DIALECT, prefix="unique ", max_input_tokens=8
                )
        self.assertLessEqual(calls, 16)

    async def test_tokenize_failures_abort_measurement(self):
        for response in (
            httpx.Response(503),
            httpx.Response(200, text="{"),
            httpx.Response(200, json={}),
            httpx.Response(200, json={"count": 0}),
        ):
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(lambda request, response=response: response)
            ) as client:
                with self.subTest(status=response.status_code), self.assertRaises(RuntimeError):
                    await make_prompt(client, "http://e", "stub", 10, DIALECT)

    async def test_prefill_requires_matching_usage_and_length_finish(self):
        good = {
            "usage": {"prompt_tokens": 4, "completion_tokens": 1},
            "choices": [{"finish_reason": "length"}],
        }
        for body, accepted in (
            (good, True),
            ({**good, "error": "failure"}, False),
            ({**good, "usage": {"prompt_tokens": 5, "completion_tokens": 1}}, False),
            ({**good, "choices": [{"finish_reason": "stop"}]}, False),
        ):
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request, body=body: httpx.Response(200, json=body)
                )
            ) as client:
                with (
                    patch.object(
                        prefill_probe, "make_prompt", AsyncMock(return_value=("prompt", 4))
                    ),
                    redirect_stdout(io.StringIO()),
                ):
                    if accepted:
                        samples = await probe_prefill(
                            client, "http://e", "stub", DIALECT, lens=(4,), repeats=2
                        )
                        self.assertEqual([row[0] for row in samples], [4, 4])
                        self.assertTrue(all(row[1] >= 0 for row in samples))
                    else:
                        with self.assertRaisesRegex(RuntimeError, "exact token usage"):
                            await probe_prefill(client, "http://e", "stub", DIALECT, lens=(4,))

    async def test_live_context_bounds_prefill_before_completion(self):
        sent = []

        def respond(request):
            if request.url.path == "/tokenize":
                return httpx.Response(200, json={"count": 1, "max_model_len": 16384})
            body = json.loads(request.content)
            prompt_tokens = len(body["prompt"])
            sent.append(prompt_tokens)
            if prompt_tokens + body["max_tokens"] > 16384:
                return httpx.Response(400, text="maximum context length is 16384 tokens")
            return httpx.Response(
                200,
                json={
                    "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 1},
                    "choices": [{"finish_reason": "length"}],
                },
            )

        async def prompt(client, url, model, target, dialect, chars_per_token, **kwargs):
            return "x" * target, target

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch.object(prefill_probe, "make_prompt", side_effect=prompt):
                limit = await engine_context_limit(client, "http://e", "stub", DIALECT)
                sweep = bounded_sweep(Sweep(), limit)
                with redirect_stdout(io.StringIO()):
                    samples = await probe_prefill(
                        client,
                        "http://e",
                        "stub",
                        DIALECT,
                        sweep.prefill_lens,
                        repeats=1,
                        max_model_len=limit,
                    )
                self.assertEqual(len(samples), len(sweep.prefill_lens))
                self.assertEqual(max(sent), 16300)
                with self.assertRaisesRegex(ValueError, "exceeds.*max_model_len"):
                    await probe_prefill(
                        client,
                        "http://e",
                        "stub",
                        DIALECT,
                        lens=(16384,),
                        repeats=1,
                        max_model_len=limit,
                    )
                self.assertEqual(max(sent), 16300)
        self.assertEqual(max(bounded_sweep(Sweep(), 8192).prefill_lens), 4300)

    async def test_a_dialect_with_a_context_flag_reads_the_attested_launch(self):
        class Launched(type(DIALECT)):  # type: ignore[misc]
            context_limit_flag = "--max_seq_len"

        def refuse(request):
            raise AssertionError(f"the engine was asked for {request.url.path}")

        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
            for args in (["--max_seq_len", "32768"], ["--max_seq_len=32768"]):
                with self.subTest(args=args):
                    limit = await engine_context_limit(
                        client, "http://e", "stub", Launched(), launch={"args": args}
                    )
                    self.assertEqual(limit, 32768)
            for launch in (None, {"args": []}, {"args": ["--max_seq_len", "0"]}):
                with (
                    self.subTest(launch=launch),
                    self.assertRaisesRegex(RuntimeError, "sets no valid --max_seq_len"),
                ):
                    await engine_context_limit(
                        client, "http://e", "stub", Launched(), launch=launch
                    )

    async def test_tokenizer_must_report_live_context_limit(self):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"count": 1}))
        ) as client:
            with self.assertRaisesRegex(RuntimeError, "no valid max_model_len"):
                await engine_context_limit(client, "http://e", "stub", DIALECT)

    def test_generated_sequence_limits_bound_decode_cohorts_before_measurement(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "profiling-limits.json"
            path.write_text(
                json.dumps(
                    {
                        "schema": "narwhal.profiling-limits",
                        "schema_version": 1,
                        "engines": {"e0": 8},
                    }
                )
            )
            limits = load_sequence_limits(path, {"e0"})
            self.assertEqual(
                bounded_sweep(Sweep(), 16384, limits["e0"]).decode_concurrency,
                (1, 4, 8),
            )
            for limit, cohorts in ((48, (1, 4, 16, 48)), (64, (1, 4, 16, 48, 64))):
                with self.subTest(limit=limit):
                    self.assertEqual(
                        bounded_sweep(Sweep(), 16384, limit).decode_concurrency, cohorts
                    )
            for invalid in ({"e0": 0}, {"other": 8}, {"e0": True}):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    path.write_text(
                        json.dumps(
                            {
                                "schema": "narwhal.profiling-limits",
                                "schema_version": 1,
                                "engines": invalid,
                            }
                        )
                    )
                    load_sequence_limits(path, {"e0"})
        with self.assertRaisesRegex(ValueError, "fewer than two"):
            bounded_sweep(Sweep(), 16384, 1)

    async def measure(self, frames, *, cohort=1, tokens=3, dialect=DIALECT, sent=None):
        stream = MeasuredStream(frames)

        def answer(request):
            if sent is not None:
                sent.append(json.loads(request.content))
            return httpx.Response(200, stream=stream)

        state = {"resident": 0, "requests": 0, "epoch": 0, "cohort": cohort}
        samples = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            with patch.object(decode_probe, "time", SimpleNamespace(monotonic=lambda: stream.now)):
                try:
                    await decode_probe._one_decode_stream(
                        client,
                        "http://e",
                        "stub",
                        "prompt",
                        10,
                        state,
                        samples,
                        dialect,
                        tokens=tokens,
                    )
                finally:
                    self.assertEqual((state["resident"], state["requests"]), (0, 0))
        return samples

    async def test_decode_samples_exact_gaps_and_complete_cohorts(self):
        frames = [token(0), token(1), token(2, finish="length"), "[DONE]"]
        self.assertEqual(await self.measure(frames), [(1.0, 12.0, 0.25), (1.0, 13.0, 0.25)])
        self.assertEqual(await self.measure(frames, cohort=2), [])

    async def test_one_token_chunks_count_when_the_usage_frame_confirms_them(self):
        class Chunks(type(DIALECT)):  # type: ignore[misc]
            token_ids = False
            one_token_chunks = True

        def text(finish=None):
            return {"choices": [{"text": "x", "token_ids": None, "finish_reason": finish}]}

        usage = {"choices": [], "usage": {"completion_tokens": 3}}
        frames = [text(), text(), text("length"), usage, "[DONE]"]
        sent = []
        samples = await self.measure(frames, dialect=Chunks(), sent=sent)
        self.assertEqual(samples, [(1.0, 12.0, 0.25), (1.0, 13.0, 0.25)])
        self.assertEqual(sent[0]["stream_options"], {"include_usage": True})
        self.assertNotIn("return_token_ids", sent[0])
        short = {"choices": [], "usage": {"completion_tokens": 4}}
        for tail in ([short, "[DONE]"], ["[DONE]"]):
            with self.subTest(tail=tail), self.assertRaisesRegex(RuntimeError, "one-token chunks"):
                await self.measure([text(), text(), text("length"), *tail], dialect=Chunks())

        class Text(type(DIALECT)):  # type: ignore[misc]
            token_ids = False

        with self.assertRaisesRegex(RuntimeError, "requires exact output token IDs"):
            await self.measure(frames, dialect=Text())

    async def test_bundled_terminal_tokens_keep_counts_without_false_intervals(self):
        frames = [
            token(0),
            token(1),
            {"choices": [{"text": "xx", "token_ids": [2, 3], "finish_reason": "length"}]},
            "[DONE]",
        ]
        self.assertEqual(await self.measure(frames, tokens=4), [(1.0, 12.0, 0.25)])

    async def test_the_cohort_window_counts_every_token_of_a_bundled_chunk(self):
        bundled = {"choices": [{"text": "xx", "token_ids": [2, 3], "finish_reason": "length"}]}
        stream = MeasuredStream([token(0), token(1), bundled, "[DONE]"])
        state = {"resident": 0, "requests": 0, "epoch": 0, "cohort": 1}
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))
        ) as client:
            with patch.object(decode_probe, "time", SimpleNamespace(monotonic=lambda: stream.now)):
                await decode_probe._one_decode_stream(
                    client, "http://e", "stub", "prompt", 10, state, [], DIALECT, tokens=4
                )
        # The window starts after the first token and ends with the stream.
        self.assertEqual(state["left_delivered"] - state["join_delivered"], 3)
        self.assertEqual(state["bundles"], 1)

    async def test_invalid_token_identity_aborts_the_profile(self):
        for choice in invalid_token_choices():
            with (
                self.subTest(choice=choice),
                self.assertRaisesRegex(RuntimeError, "exact token IDs"),
            ):
                await self.measure([token(0), {"choices": [choice]}, "[DONE]"])

    async def test_decode_errors_release_resident_counters(self):
        for frames, message in (
            ([token(0)], "incomplete"),
            ([token(0), "{bad"], "malformed SSE"),
            ([token(0), {"error": "failed"}], "returned an error"),
            ([token(0), {"choices": [1]}], "invalid choices"),
            ([{"choices": [{"text": "x"}]}], "exact token IDs"),
            ([{"choices": [{"text": "xxxx", "token_ids": [1, 2, 3, 4]}]}], "exceeded"),
            ([token(0, finish="stop")], "forced token limit"),
            ([token(0, finish="length")], "terminal token count"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                await self.measure(frames)
        with self.assertRaises(httpx.ReadError):
            await self.measure([token(0), httpx.ReadError("lost")])

    async def test_decode_sweep_requires_enough_complete_cohort_intervals(self):
        frames = [token(0), token(1, finish="length"), "[DONE]"]
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, stream=MeasuredStream(frames))
            )
        ) as client:
            with (
                patch.object(decode_probe, "make_prompt", AsyncMock(return_value=("p", 10))),
                self.assertRaisesRegex(RuntimeError, "insufficient complete-cohort"),
            ):
                await probe_decode(
                    client,
                    "http://e",
                    "stub",
                    DIALECT,
                    concurrency=(1,),
                    input_lens=(10,),
                    tokens=2,
                )

    def test_decode_cells_fit_each_cohort_in_the_kv_cache(self):
        cohorts = (1, 4, 16, 48, 256)
        self.assertEqual(decode_probe.decode_cells(8192, cohorts, 64, None), cohorts)
        self.assertEqual(decode_probe.decode_cells(512, cohorts, 64, 600_000), cohorts)
        # 256 streams of 4,160 tokens exceed 600,000. 115 streams fill 80% of it.
        self.assertEqual(decode_probe.decode_cells(4096, cohorts, 64, 600_000), (1, 4, 16, 48, 115))
        # The largest cohort that fits is measured only when it exceeds every cohort that fits.
        self.assertEqual(decode_probe.decode_cells(4096, (1, 4, 64, 256), 64, 70_000), (1, 4, 13))
        self.assertEqual(decode_probe.decode_cells(4096, (1, 16, 256), 64, 70_000), (1, 16))
        # Fewer than two cohorts that fit skip the input length.
        self.assertEqual(decode_probe.decode_cells(8192, cohorts, 64, 10_000), ())

    async def sweep_calls(
        self,
        concurrency,
        capacity,
        *,
        overlap_tokens=64,
        skipped=None,
        dialect=DIALECT,
        block_tokens=None,
        input_lens=(512, 4096, 8192),
    ):
        """Run a three-length decode sweep and return each cohort's (input, size, tokens)."""
        calls: list[tuple[int, int, int]] = []

        async def cohort(client, url, model, prompt, input_len, size, tokens, dialect):
            calls.append((input_len, size, tokens))
            state = {"cohort": size, "first_at": 0.0, "last_join_at": 10.0, "left_at": 5.0}
            if tokens < overlap_tokens:
                return [], state
            return [(float(size), float(size * input_len), 0.01)] * (2 * size), state

        async def prompt(client, url, model, target, *args, **kwargs):
            return "p", target

        with (
            patch.object(decode_probe, "make_prompt", side_effect=prompt),
            patch.object(decode_probe, "_decode_cohort", side_effect=cohort),
            redirect_stdout(io.StringIO()),
        ):
            samples = await probe_decode(
                None,
                "http://e",
                "stub",
                dialect,
                concurrency=concurrency,
                input_lens=input_lens,
                tokens=64,
                max_model_len=32762,
                kv_capacity_tokens=capacity,
                block_tokens=block_tokens,
                skipped=skipped,
            )
        return calls, samples

    async def test_engine_error_reruns_the_cohort_and_keeps_its_intervals(self):
        """A lost KV transfer fails one cohort.

        Its rerun supplies the cell, and a third consecutive engine error stops the sweep.
        """
        errors = (
            decode_probe.DecodeEngineError("decode probe returned an error"),
            httpx.ReadTimeout("timed out"),
        )
        for (failures, raises), error in itertools.product(
            ((1, False), (2, False), (3, True)), errors
        ):
            with self.subTest(failures=failures, error=type(error).__name__):
                calls: list[tuple[int, int]] = []
                left = {"n": failures}

                async def cohort(
                    client,
                    url,
                    model,
                    prompt,
                    input_len,
                    size,
                    tokens,
                    dialect,
                    calls=calls,
                    left=left,
                    error=error,
                ):
                    calls.append((input_len, size))
                    if input_len == 4096 and size == 16 and len(calls) > 2 and left["n"]:
                        left["n"] -= 1
                        raise error
                    state = {"cohort": size, "first_at": 0.0, "last_join_at": 10.0, "left_at": 5.0}
                    return [(float(size), float(size * input_len), 0.01)] * (2 * size), state

                async def prompt(client, url, model, target, *args, **kwargs):
                    return "p", target

                with (
                    patch.object(decode_probe, "make_prompt", side_effect=prompt),
                    patch.object(decode_probe, "_decode_cohort", side_effect=cohort),
                    redirect_stdout(io.StringIO()) as out,
                ):
                    run = probe_decode(
                        None,
                        "http://e",
                        "stub",
                        DIALECT,
                        concurrency=(1, 16),
                        input_lens=(512, 4096),
                        tokens=64,
                    )
                    if raises:
                        with self.assertRaises(type(error)):
                            await run
                        continue
                    samples = await run
                self.assertEqual(len(samples), 4)
                self.assertEqual(calls.count((4096, 16)), 1 + failures)
                self.assertEqual(out.getvalue().count("rerun after engine error"), failures)

    async def test_decode_sweep_measures_the_same_cells_when_every_cohort_fits(self):
        """A 64-sequence engine with a large KV cache fits every cohort.

        The KV bound changes no cell.
        """
        cohorts = (1, 4, 16, 48, 64)
        warmup = [(512, c, 64) for c in cohorts]
        cells = [(n, c, 64) for n in (512, 4096, 8192) for c in cohorts]
        engines = (
            (None, DIALECT, None),
            (1_481_418, DIALECT, 16),
            (967_728, SGLANG_DIALECT, 1),
            (967_728, DIALECT, 16),
        )
        for capacity, dialect, block in engines:
            with self.subTest(capacity=capacity, dialect=dialect.name):
                skipped: list[dict[str, object]] = []
                calls, samples = await self.sweep_calls(
                    cohorts, capacity, skipped=skipped, dialect=dialect, block_tokens=block
                )
                self.assertEqual(calls, warmup + cells)
                self.assertEqual(len(samples), 15)
                self.assertEqual(skipped, [])
        # Overlap retries that reached about 1,500 tokens on a lagged 8,192-token cohort size
        # their streams the same way.
        lagged = [
            await self.sweep_calls(
                cohorts, capacity, overlap_tokens=1500, dialect=dialect, block_tokens=block
            )
            for capacity, dialect, block in engines
        ]
        for run in lagged[1:]:
            self.assertEqual(run, lagged[0])
        self.assertIn((8192, 64, 1728), lagged[0][0])

    async def test_decode_sweep_skips_cohorts_that_exceed_the_kv_cache(self):
        skipped: list[dict[str, object]] = []
        calls, samples = await self.sweep_calls((1, 4, 16, 48, 256), 600_000, skipped=skipped)
        # 115 and 58 streams fill 80% of the cache at 4,096 and 8,192 input tokens, and each is
        # warmed before it is measured.
        self.assertEqual(
            [(n, c) for n, c, _ in calls],
            [(512, c) for c in (1, 4, 16, 48, 256)] * 2
            + [(4096, 115)]
            + [(4096, c) for c in (1, 4, 16, 48, 115)]
            + [(8192, 58)]
            + [(8192, c) for c in (1, 4, 16, 48, 58)],
        )
        self.assertEqual(max(sample[0] for sample in samples), 256)
        self.assertEqual(
            skipped,
            [
                {
                    "input_tokens": n,
                    "concurrency": 256,
                    "kv_tokens": 256 * (n + 64),
                    "kv_capacity_tokens": 600_000,
                }
                for n in (4096, 8192)
            ],
        )
        with self.assertRaisesRegex(ValueError, "fewer than two decode input lengths"):
            await self.sweep_calls((1, 4, 16, 48, 256), 10_000)

    async def test_a_default_limit_engine_measures_what_its_kv_cache_holds(self):
        """An SGLang engine at its default limit of 256 measures its KV-bound cohort per length."""
        for capacity, largest, covered in (
            (967_728, {512: 256, 4096: 168, 8192: 88}, 88),
            (470_000, {512: 256, 4096: 81, 8192: 48}, 48),
        ):
            with self.subTest(capacity=capacity):
                skipped: list[dict[str, object]] = []
                calls, samples = await self.sweep_calls(
                    (1, 4, 16, 48, 256),
                    capacity,
                    skipped=skipped,
                    dialect=SGLANG_DIALECT,
                    block_tokens=1,
                )
                measured: dict[int, int] = {}
                for n, c, _ in calls:
                    measured[n] = max(measured.get(n, 0), c)
                self.assertEqual(measured, largest)
                self.assertEqual(
                    [(cell["input_tokens"], cell["concurrency"]) for cell in skipped],
                    [(4096, 256), (8192, 256)],
                )
                # Decode seats stop at the cohort of the cell that held the most KV tokens.
                self.assertEqual(instance_probe.covered_decode_requests(samples), covered)

    async def test_a_kv_bound_cohort_that_cannot_complete_is_dropped(self):
        """The sweep keeps the cells it measured when its KV-bound cohort cannot overlap."""
        calls: list[tuple[int, int]] = []

        async def cohort(client, url, model, prompt, input_len, size, tokens, dialect):
            calls.append((input_len, size))
            # The 115-stream cohort's second repeat never overlaps, and nothing can lengthen it.
            if (input_len, size) == (4096, 115) and calls.count((4096, 115)) == 3:
                return [], {"cohort": size}
            return [(float(size), float(size * input_len), 0.01)] * (2 * size), {"cohort": size}

        evidence: list[dict[str, object]] = []
        skipped: list[dict[str, object]] = []
        with (
            patch.object(decode_probe, "make_prompt", side_effect=lambda *a, **k: ("p", a[3])),
            patch.object(decode_probe, "_decode_cohort", side_effect=cohort),
            redirect_stdout(io.StringIO()),
        ):
            samples = await probe_decode(
                None,
                "http://e",
                "stub",
                DIALECT,
                concurrency=(1, 4, 16, 48, 256),
                input_lens=(512, 4096, 8192),
                tokens=64,
                evidence=evidence,
                max_model_len=32762,
                repeats=2,
                kv_capacity_tokens=600_000,
                skipped=skipped,
            )
        cells = [(row["input_tokens"], row["concurrency"]) for row in evidence]
        self.assertNotIn((4096, 115), cells)
        self.assertEqual(len(cells), 2 * 14)
        self.assertEqual(len(samples), 14)
        self.assertNotIn(115.0, [sample[0] for sample in samples])
        self.assertIn(58.0, [sample[0] for sample in samples])
        self.assertEqual(
            [(cell["input_tokens"], cell["concurrency"]) for cell in skipped],
            [(4096, 256), (4096, 115), (8192, 256)],
        )
        self.assertEqual(
            skipped[1]["reason"],
            "decode probe has insufficient complete-cohort intervals: got 0, need 230, "
            "isl=4096, c=115, tokens=64",
        )
        self.assertEqual(skipped[1]["kv_tokens"], 115 * (4096 + 64))

    async def test_a_length_left_with_one_cohort_by_a_dropped_cohort_is_dropped(self):
        """A dropped KV-bound cohort that leaves one cohort at its length drops the length."""

        async def cohort(client, url, model, prompt, input_len, size, tokens, dialect):
            # Only the requested cohorts complete. The 2-stream KV-bound cohort never overlaps.
            if size not in (1, 4):
                return [], {"cohort": size}
            return [(float(size), float(size * input_len), 0.01 + size * 1e-4)] * (2 * size), {
                "cohort": size
            }

        # Four 8,192-token streams exceed the cache, so that length measures 1 and 2 streams.
        capacity = 3 * (8192 + 64) + 10
        self.assertEqual(decode_probe.decode_cells(8192, (1, 4), 64, capacity), (1, 2))
        for input_lens, measured in (((512, 4096, 8192), (512, 4096)), ((4096, 8192), None)):
            with self.subTest(input_lens=input_lens):
                evidence: list[dict[str, object]] = []
                skipped: list[dict[str, object]] = []
                with (
                    patch.object(
                        decode_probe, "make_prompt", side_effect=lambda *a, **k: ("p", a[3])
                    ),
                    patch.object(decode_probe, "_decode_cohort", side_effect=cohort),
                    redirect_stdout(io.StringIO()),
                ):
                    sweep = probe_decode(
                        None,
                        "http://e",
                        "stub",
                        DIALECT,
                        concurrency=(1, 4),
                        input_lens=input_lens,
                        tokens=64,
                        evidence=evidence,
                        max_model_len=32768,
                        kv_capacity_tokens=capacity,
                        skipped=skipped,
                    )
                    if measured is None:
                        with self.assertRaisesRegex(
                            ValueError,
                            r"fewer than two decode input lengths after dropping c=2 at "
                            r"isl=8192 \(decode probe has insufficient complete-cohort",
                        ):
                            await sweep
                        continue
                    samples = await sweep
                self.assertEqual(sorted({sample[1] / sample[0] for sample in samples}), [*measured])
                self.assertEqual(sorted({row["input_tokens"] for row in evidence}), [*measured])
                # The sidecar records the requested cohort measured at the dropped length.
                self.assertEqual(
                    [(cell["input_tokens"], cell["concurrency"]) for cell in skipped],
                    [(8192, 4), (8192, 2), (8192, 1)],
                )
                self.assertEqual(
                    skipped[2]["reason"],
                    "fewer than two cohorts remain at isl=8192 after dropping c=2",
                )
                self.assertEqual(skipped[2]["kv_tokens"], 8192 + 64)

    async def test_a_length_where_one_cohort_fits_records_why_that_cohort_is_skipped(self):
        """The cohort that fits at a skipped length records the reason, apart from the others."""

        async def cohort(client, url, model, prompt, input_len, size, tokens, dialect):
            return [(float(size), float(size * input_len), 0.01)] * (2 * size), {"cohort": size}

        # One 8,256-token stream fits 12,000 KV tokens and four exceed it. Without a requested
        # cohort that fits, the one stream that fills at most 80% of the cache is that cohort.
        for concurrency in ((1, 4, 16), (4, 16)):
            with self.subTest(concurrency=concurrency):
                skipped: list[dict[str, object]] = []
                with (
                    patch.object(
                        decode_probe, "make_prompt", side_effect=lambda *a, **k: ("p", a[3])
                    ),
                    patch.object(decode_probe, "_decode_cohort", side_effect=cohort),
                    redirect_stdout(io.StringIO()) as output,
                ):
                    await probe_decode(
                        None,
                        "http://e",
                        "stub",
                        DIALECT,
                        concurrency=concurrency,
                        input_lens=(512, 1024, 8192),
                        tokens=64,
                        max_model_len=32768,
                        kv_capacity_tokens=12_000,
                        skipped=skipped,
                    )
                cell = {"input_tokens": 8192, "kv_capacity_tokens": 12_000}
                self.assertEqual(
                    sorted(
                        (row for row in skipped if row["input_tokens"] == 8192),
                        key=lambda row: row["concurrency"],
                    ),
                    [
                        {
                            **cell,
                            "concurrency": 1,
                            "kv_tokens": 8256,
                            "reason": "fewer than two cohorts fit at isl=8192",
                        },
                        {**cell, "concurrency": 4, "kv_tokens": 4 * 8256},
                        {**cell, "concurrency": 16, "kv_tokens": 16 * 8256},
                    ],
                )
                printed = output.getvalue()
                self.assertIn(
                    "isl=8192   skipped c=4,16: cohorts exceed 12000 KV tokens\n", printed
                )
                self.assertIn(
                    "isl=8192   skipped c=1: fewer than two cohorts fit at isl=8192\n", printed
                )

    def test_decode_cells_count_whole_blocks_and_the_decode_reserve(self):
        # A vLLM stream of 100 input and 64 output tokens takes 11 blocks of 16, and the pool
        # keeps its null block back.
        null = {"block_tokens": 16, "reserved_blocks": DIALECT.kv_reserved_blocks}
        self.assertEqual(
            decode_probe.decode_cells(100, (1, 2, 8), 64, 16 + 8 * 176, **null), (1, 2, 8)
        )
        # Without room for 8 streams, 80% of the cache holds 6.
        self.assertEqual(
            decode_probe.decode_cells(100, (1, 2, 8), 64, 15 + 8 * 176, **null), (1, 2, 6)
        )
        # An SGLang decode engine holds 512 tokens free for each running request, and keeps no
        # block back.
        cohorts = (1, 4, 16, 48, 64)
        reserve = {"reserved": SGLANG_DIALECT.decode_reserved_tokens, "block_tokens": 1}
        self.assertEqual(SGLANG_DIALECT.kv_reserved_blocks, 0)
        self.assertEqual(
            decode_probe.decode_cells(8192, cohorts, 64, 64 * 8704, **reserve), cohorts
        )
        self.assertEqual(
            decode_probe.decode_cells(8192, cohorts, 64, 64 * 8704 - 1, **reserve),
            (1, 4, 16, 48, 51),
        )

    async def test_decode_retry_keeps_lagged_streams_within_whole_kv_blocks(self):
        """A lagged cohort retries only with streams whose blocks still fit in the KV cache."""

        async def cohort(client, url, model, prompt, input_len, size, tokens, dialect):
            # The four-stream cohort at 100 tokens joins late and needs 192 tokens to overlap.
            state = {"cohort": size, "first_at": 0.0, "last_join_at": 10.0, "left_at": 5.0}
            if size == 4 and input_len == 100 and tokens < 192:
                return [], state
            return [(float(size), float(input_len), 0.01)] * (2 * size), state

        async def sweep(block_tokens):
            with (
                patch.object(decode_probe, "make_prompt", side_effect=lambda *a, **k: ("p", a[3])),
                patch.object(decode_probe, "_decode_cohort", side_effect=cohort),
                redirect_stdout(io.StringIO()),
            ):
                return await probe_decode(
                    None,
                    "http://e",
                    "stub",
                    DIALECT,
                    concurrency=(1, 4),
                    input_lens=(100, 50),
                    tokens=64,
                    max_model_len=4096,
                    kv_capacity_tokens=1200,
                    block_tokens=block_tokens,
                )

        # Without blocks, 1,200 tokens hold four streams of 300: 100 input and 192 output fit.
        self.assertEqual(len(await sweep(None)), 4)
        # With 16-token blocks and one block held back, four streams get 288 tokens each.
        with self.assertRaisesRegex(
            RuntimeError, "insufficient complete-cohort.*isl=100, c=4, tokens=64"
        ):
            await sweep(16)

    async def test_decode_sweep_warms_each_cohort_where_it_first_fits(self):
        calls, samples = await self.sweep_calls(
            (1, 4, 16, 48, 256), 600_000, input_lens=(8192, 512)
        )
        small = [(8192, c, 64) for c in (1, 4, 16, 48, 58)]
        self.assertEqual(
            calls,
            small + small + [(512, 256, 64)] + [(512, c, 64) for c in (1, 4, 16, 48, 256)],
        )
        self.assertEqual(len(samples), 10)

    async def test_decode_sweep_rechecks_input_lengths_after_tokenizing(self):
        """A prompt that tokenizes past a KV boundary drops its length, and the sweep says so."""

        async def cohort(client, url, model, prompt, input_len, size, tokens, dialect):
            state = {"cohort": size}
            return [(float(size), float(input_len), 0.01)] * (2 * size), state

        async def prompt(client, url, model, target, *args, **kwargs):
            return "p", target + 2

        with (
            patch.object(decode_probe, "make_prompt", side_effect=prompt),
            patch.object(decode_probe, "_decode_cohort", side_effect=cohort),
            redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(ValueError, "fewer than two decode input lengths"),
        ):
            # Two streams of 200 input and 64 output tokens fit in 528 tokens; of 202, only one.
            await probe_decode(
                None,
                "http://e",
                "stub",
                DIALECT,
                concurrency=(1, 2),
                input_lens=(100, 200),
                tokens=64,
                max_model_len=4096,
                kv_capacity_tokens=528,
            )

    async def test_decode_sweep_fills_a_cohort_of_its_engine_limit_through_the_pool(self):
        """The profiler's pool holds every stream of a cohort at the engine's sequence limit."""
        cohorts = bounded_sweep(Sweep(decode_concurrency=(1, 16)), 131072, 64).decode_concurrency
        self.assertEqual(cohorts, (1, 16, 64))
        connections = fleet_probe._pool_size(
            Sweep(decode_concurrency=(1, 16)),
            1,
            2,
            paired=False,
            limits={"e0": 64},
            targets=[SimpleNamespace(iid="e0")],
        )
        engine = SimulatedEngine("e0", token_interval_s=0.01)
        url = await engine.start("127.0.0.1", 0)
        pool = httpx.Limits(max_connections=connections, max_keepalive_connections=connections)
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(20.0, connect=5.0), limits=pool
            ) as client:
                with redirect_stdout(io.StringIO()):
                    samples = await probe_decode(
                        client,
                        url,
                        "m",
                        DIALECT,
                        concurrency=cohorts,
                        tokens=16,
                        input_lens=(32, 64),
                        max_model_len=131072,
                    )
        finally:
            await engine.close()
        self.assertEqual(max(sample[0] for sample in samples), 64)

    def test_overlapping_tokens_cover_the_admission_lag(self):
        lagged = {"cohort": 4, "first_at": 0.0, "last_join_at": 10.0, "left_at": 5.0}
        self.assertEqual(decode_probe._overlapping_tokens(lagged, 64, None), 64 + 128)
        self.assertIsNone(decode_probe._overlapping_tokens(lagged, 64, 150))
        overlapped = {"cohort": 4, "first_at": 0.0, "last_join_at": 2.0, "left_at": 5.0}
        self.assertIsNone(decode_probe._overlapping_tokens(overlapped, 64, None))
        self.assertIsNone(decode_probe._overlapping_tokens({"cohort": 4}, 64, None))

    async def test_decode_sweep_retries_a_lagged_cohort_with_overlapping_tokens(self):
        calls: list[int] = []

        async def lagged(client, url, model, prompt, input_len, state, observed, dialect, tokens):
            calls.append(tokens)
            state.setdefault("first_at", 0.0)
            if tokens < 128:
                state["last_join_at"] = 10.0
                state.setdefault("left_at", 5.0)
                return
            observed.extend((4.0, float(input_len), 0.01) for _ in range(2))

        evidence: list[dict[str, object]] = []
        with (
            patch.object(decode_probe, "make_prompt", AsyncMock(return_value=("p", 100))),
            patch.object(decode_probe, "_one_decode_stream", side_effect=lagged),
        ):
            await probe_decode(
                None,
                "http://e",
                "stub",
                DIALECT,
                concurrency=(4,),
                input_lens=(100,),
                tokens=64,
                evidence=evidence,
                max_model_len=4096,
            )
        # One unmeasured warmup cohort at each concurrency precedes the sweep.
        self.assertEqual(calls, [64] * 4 + [64] * 4 + [192] * 4)
        self.assertEqual([row["tokens"] for row in evidence], [192])
        calls.clear()
        with (
            patch.object(decode_probe, "make_prompt", AsyncMock(return_value=("p", 100))),
            patch.object(decode_probe, "_one_decode_stream", side_effect=lagged),
            self.assertRaisesRegex(RuntimeError, "insufficient complete-cohort.*tokens=64"),
        ):
            await probe_decode(
                None,
                "http://e",
                "stub",
                DIALECT,
                concurrency=(4,),
                input_lens=(100,),
                tokens=64,
                max_model_len=250,
            )
        self.assertEqual(calls, [64] * 4 + [64] * 4)

    async def test_decode_sweep_retries_until_the_cohort_overlaps(self):
        calls: list[int] = []

        async def lagged(client, url, model, prompt, input_len, state, observed, dialect, tokens):
            calls.append(tokens)
            state.setdefault("first_at", 0.0)
            if tokens < 500:
                state["last_join_at"] = 10.0
                state.setdefault("left_at", 5.0)
                return
            observed.extend((4.0, float(input_len), 0.01) for _ in range(2))

        evidence: list[dict[str, object]] = []
        with (
            patch.object(decode_probe, "make_prompt", AsyncMock(return_value=("p", 100))),
            patch.object(decode_probe, "_one_decode_stream", side_effect=lagged),
        ):
            await probe_decode(
                None,
                "http://e",
                "stub",
                DIALECT,
                concurrency=(4,),
                input_lens=(100,),
                tokens=64,
                evidence=evidence,
                max_model_len=4096,
            )
        self.assertEqual(calls, [64] * 4 + [64] * 4 + [192] * 4 + [576] * 4)
        self.assertEqual([row["tokens"] for row in evidence], [576])
        calls.clear()
        with (
            patch.object(decode_probe, "make_prompt", AsyncMock(return_value=("p", 100))),
            patch.object(decode_probe, "_one_decode_stream", side_effect=lagged),
            self.assertRaisesRegex(RuntimeError, "insufficient complete-cohort.*tokens=192"),
        ):
            await probe_decode(
                None,
                "http://e",
                "stub",
                DIALECT,
                concurrency=(4,),
                input_lens=(100,),
                tokens=64,
                max_model_len=400,
            )
        self.assertEqual(calls, [64] * 4 + [64] * 4 + [192] * 4)

    async def test_a_slowdown_through_consecutive_prefills_moves_one_sample_of_each_length(self):
        def answer(request):
            body = json.loads(request.content)
            n = int(body["prompt"].removeprefix("p"))
            return httpx.Response(
                200,
                json={
                    "usage": {"prompt_tokens": n, "completion_tokens": 1},
                    "choices": [{"finish_reason": "length"}],
                },
            )

        clock = {"now": 0.0, "calls": 0}
        order: list[int] = []

        def monotonic():
            # Each request reads the clock before and after. The second to fourth requests run 50 ms
            # slow.
            clock["calls"] += 1
            if clock["calls"] % 2 == 0:
                request = clock["calls"] // 2
                n = order[request - 1]
                clock["now"] += n / 10_000 + (0.05 if 2 <= request <= 4 else 0.0)
            return clock["now"]

        async def prompt(client, url, model, target, *args, **kwargs):
            return f"p{target}", target

        real_post = httpx.AsyncClient.post

        async def post(self, url, *, json=None, **kwargs):
            order.append(int(json["prompt"].removeprefix("p")))
            return await real_post(self, url, json=json, **kwargs)

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            with (
                patch.object(prefill_probe, "make_prompt", side_effect=prompt),
                patch.object(prefill_probe, "time", SimpleNamespace(monotonic=monotonic)),
                patch.object(httpx.AsyncClient, "post", post),
                redirect_stdout(io.StringIO()),
            ):
                samples = await probe_prefill(
                    client, "http://e", "stub", DIALECT, lens=(100, 200, 300), repeats=3
                )
        self.assertEqual(order, [100, 200, 300] * 3)
        medians = {
            n: sorted(elapsed for length, elapsed in samples if length == n)[1]
            for n in (100, 200, 300)
        }
        for n, median in medians.items():
            self.assertAlmostEqual(median, n / 10_000)

    async def test_a_step_in_the_engines_pace_stays_out_of_the_decode_cells(self):
        """Each repeat is a pass over every cell.

        A cell over its pass's level does not carry a step that holds from the middle of a pass to
        the end of the sweep.
        """
        calls: list[tuple[int, int]] = []

        def base(input_len, size):
            return 0.010 + 1e-4 * size + 1e-8 * size * input_len

        async def cohort(client, url, model, prompt, input_len, size, tokens, dialect):
            calls.append((input_len, size))
            # Three warm-up cohorts, nine in the first pass, then a step 8% slower from the
            # fifth cohort of the second pass on.
            level = 1.08 if len(calls) > 3 + 9 + 4 else 1.0
            gap = base(input_len, size) * level
            return [(float(size), float(size * input_len), gap)] * (2 * size), {"cohort": size}

        evidence: list[dict[str, object]] = []
        with (
            patch.object(decode_probe, "make_prompt", side_effect=lambda *a, **k: ("p", a[3])),
            patch.object(decode_probe, "_decode_cohort", side_effect=cohort),
            redirect_stdout(io.StringIO()),
        ):
            samples = await probe_decode(
                None,
                "http://e",
                "stub",
                DIALECT,
                concurrency=(1, 4, 8),
                input_lens=(512, 4096, 8192),
                tokens=64,
                repeats=3,
                evidence=evidence,
            )
        # Every pass visits every cell before the next pass starts.
        self.assertEqual(calls[3:12], calls[12:21])
        self.assertEqual(calls[12:21], calls[21:30])
        ratios = [gap / base(int(kv / requests), int(requests)) for requests, kv, gap in samples]
        for ratio in ratios:
            self.assertAlmostEqual(ratio, ratios[0], places=9)
        self.assertEqual(
            sorted({row["repeat"] for row in evidence}), [0, 1, 2], "each replicate is a pass"
        )
        self.assertTrue(all("pass_level" in row for row in evidence))

    def test_pass_levels_follow_the_cells_of_each_pass(self):
        gaps = {
            (512, 1): [0.010, 0.0108, 0.010],
            (512, 4): [0.011, 0.01188, 0.011],
            # One slowed cohort moves its cell's pass and not the level.
            (4096, 1): [0.010, 0.0108, 0.015],
        }
        levels = decode_probe.pass_levels(gaps)
        self.assertEqual([round(level, 6) for level in levels], [1.0, 1.08, 1.0])
        self.assertEqual(decode_probe.pass_levels({(512, 1): [0.01, 0.02]}), [1.0, 1.0])
        self.assertEqual(decode_probe.pass_levels({}), [])

    async def test_decode_sweep_measures_a_repeated_length_or_cohort_once(self):
        """A repeated input length, cohort or tokenized length is one cell in each pass."""
        calls: list[tuple[int, int]] = []

        async def cohort(client, url, model, prompt, input_len, size, tokens, dialect):
            calls.append((input_len, size))
            return [(float(size), float(size * input_len), 0.01 + 1e-4 * size)] * (2 * size), {}

        async def prompt(client, url, model, target, *args, **kwargs):
            # 500 and 512 tokenize to the same prompt length.
            return "p", 512 if target == 500 else target

        for lens, cohorts in (
            ((512, 512, 4096), (1, 4)),
            ((512, 4096), (1, 1, 4)),
            ((500, 512, 4096), (1, 4)),
        ):
            for repeats in (1, 3):
                calls.clear()
                with (
                    self.subTest(lens=lens, cohorts=cohorts, repeats=repeats),
                    patch.object(decode_probe, "make_prompt", side_effect=prompt),
                    patch.object(decode_probe, "_decode_cohort", side_effect=cohort),
                    redirect_stdout(io.StringIO()) as out,
                ):
                    samples = await probe_decode(
                        None,
                        "http://e",
                        "stub",
                        DIALECT,
                        concurrency=cohorts,
                        input_lens=lens,
                        tokens=64,
                        repeats=repeats,
                    )
                    cells = [(512, 1), (512, 4), (4096, 1), (4096, 4)]
                    self.assertEqual(calls, [(512, 1), (512, 4)] + cells * repeats)
                    self.assertEqual(sorted((int(kv / n), int(n)) for n, kv, _ in samples), cells)
                    self.assertRegex(out.getvalue(), r"repeated|tokenizes to a measured length")

    def test_pass_levels_refuse_cells_with_different_pass_counts(self):
        gaps = {(512, 1): [0.01, 0.01], (512, 4): [0.011] * 4, (4096, 1): [0.01, 0.01]}
        with self.assertRaisesRegex(ValueError, "one gap from each pass"):
            decode_probe.pass_levels(gaps)

    async def test_decode_sweep_uses_total_service_time_when_tokens_burst(self):

        async def burst(client, url, model, prompt, input_len, state, observed, tokens, dialect):
            observed.extend(
                (1.0, float(input_len + index), gap) for index, gap in enumerate((0.01, 0.01, 0.07))
            )

        with (
            patch.object(decode_probe, "make_prompt", AsyncMock(return_value=("p", 128))),
            patch.object(decode_probe, "_one_decode_stream", side_effect=burst),
        ):
            samples = await probe_decode(
                None, "http://e", "stub", DIALECT, concurrency=(1,), input_lens=(128,), tokens=4
            )
        self.assertAlmostEqual(samples[0][2], 0.03)

    async def test_a_slowdown_through_one_cohort_stays_out_of_the_cell(self):
        # The second of three measured cohorts runs while the engine slows every stream, as a live
        # sweep's first concurrent cell did. The warm-up cohort comes first.
        cohorts: list[int] = []

        async def slowed(client, url, model, prompt, input_len, state, observed, *_):
            cohorts.append(1)
            gap = 0.03 if len(cohorts) == 3 else 0.01
            observed.extend((1.0, float(input_len + index), gap) for index in range(3))

        self.assertEqual(Sweep().decode_repeats, 3)
        evidence: list[dict[str, object]] = []
        with (
            patch.object(decode_probe, "make_prompt", AsyncMock(return_value=("p", 128))),
            patch.object(decode_probe, "_one_decode_stream", side_effect=slowed),
        ):
            samples = await probe_decode(
                None,
                "http://e",
                "stub",
                DIALECT,
                concurrency=(1,),
                input_lens=(128,),
                tokens=4,
                repeats=Sweep().decode_repeats,
                evidence=evidence,
            )
        self.assertEqual(len(cohorts), 4)
        self.assertAlmostEqual(samples[0][2], 0.01)
        # Each replicate keeps its mean. Only the one the cell takes keeps its raw intervals.
        self.assertEqual(
            [(row["repeat"], round(row["mean_interval_s"], 3)) for row in evidence],
            [(0, 0.01), (1, 0.03), (2, 0.01)],
        )
        self.assertEqual([("intervals" in row) for row in evidence], [False, False, True])

    async def test_a_first_batch_size_compile_stays_out_of_the_fit(self):
        seen: set[int] = set()

        async def compiling(client, url, model, prompt, input_len, state, observed, *_):
            # A batch size compiles on its first cohort.
            size = int(state["cohort"])
            gap = 0.01 if size in seen else 0.07
            if state.setdefault("streams", 0) == size - 1:
                seen.add(size)
            state["streams"] += 1
            observed.extend((float(size), float(input_len), gap) for _ in range(2))

        with (
            patch.object(decode_probe, "make_prompt", AsyncMock(return_value=("p", 128))),
            patch.object(decode_probe, "_one_decode_stream", side_effect=compiling),
        ):
            samples = await probe_decode(
                None, "http://e", "stub", DIALECT, concurrency=(1, 2), input_lens=(128,), tokens=4
            )
        self.assertEqual([round(sample[2], 3) for sample in samples], [0.01, 0.01])

    def test_the_prefill_share_cohort_holds_half_the_requests_at_the_middle_kv_size(self):
        row = profile(decode_min_kv_tokens=1000, decode_max_kv_tokens=99_000)
        self.assertEqual(decode_probe.share_cohort(row), (8, 3125, 3125))
        self.assertEqual(decode_probe.share_cohort(row, max_model_len=4096), (8, 2048, 2048))
        with self.assertRaisesRegex(ValueError, "at least 6"):
            decode_probe.share_cohort(replace(row, decode_min_kv_tokens=1, decode_max_kv_tokens=40))

    async def test_prefill_share_step_measures_resident_intervals_beside_poisson_legs(self):
        """A run's stall counts the legs that completed in the full cohort's window.

        Its interval is the window over each stream's delivered tokens, bundled ones included.
        """
        row = profile(ttft_a=0.0, ttft_b=0.001, ttft_c=0.0, decode_max_requests=4)
        legs, active = [], []

        class Legs:
            def __init__(self, client, url, model, prompt, dialect, rate, *, seed, timeout_s):
                self.rate, self.seed, self.sent, self.done = rate, seed, [], []
                legs.append(self)

            async def __aenter__(self):
                # One leg completes before the window and one after it.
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
        # A warm cohort runs first, then share 0 without legs.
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
        # Five seconds of stall beside ten seconds of decode at the base interval.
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
        # Ten seconds of decode at a 20 ms base, stalled for 2 s and then for 5 s.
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
                # The legs take the longest measured prompt.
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
        """With cohorts skipped for KV, the request and KV bounds meet at a measured cell."""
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
        # The cell with the most KV tokens need not sit at the longest input length.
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
                    # Cached prefill fails before the decode sweep runs.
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
                # The sidecar names the limits file from any working directory.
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
            # A run without warm-up writes no warmup_requests field to the sidecar.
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
            # The new prefill coefficients drop the share fit priced with the old ones.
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


class PoolSizeTests(unittest.TestCase):
    def test_a_paired_cohort_gets_a_connection_for_each_leg(self):
        sweep = Sweep(decode_concurrency=(1, 4, 16, 48))
        self.assertEqual(fleet_probe._pool_size(sweep, 1, 8, paired=False), 56)
        self.assertEqual(fleet_probe._pool_size(sweep, 1, 8, paired=True), 104)

    def test_a_colocated_run_holds_one_cohort_at_a_time(self):
        """Engines that share a GPU take turns, so the pool holds one cohort at the top limit."""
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
            # A paired SGLang lane at the default request cap.
            ({"e0": 256, "e1": 256}, True, 1, 256 * 2 + 8),
            # An engine limit below the sweep keeps the sweep's largest cohort.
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
        # Only the engines this run profiles size the pool.
        self.assertEqual(
            fleet_probe._pool_size(
                sweep, 1, 8, paired=False, limits={"e0": 32, "e1": 128}, targets=engines[:1]
            ),
            48 + 8,
        )
