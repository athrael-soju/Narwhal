"""How the profile probe sweeps decode cohorts within the KV cache."""

import io
import itertools
import json
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from narwhal.backends import load as load_backend
from narwhal.profiling.probe import decode as decode_probe
from narwhal.profiling.probe import fleet as fleet_probe
from narwhal.profiling.probe import instance as instance_probe
from narwhal.profiling.probe import prefill as prefill_probe
from narwhal.profiling.probe.decode import probe_decode
from narwhal.profiling.probe.prefill import probe_prefill
from narwhal.profiling.probe.sweep import Sweep, bounded_sweep
from tests.fixtures import invalid_token_choices
from tests.profiling.probe_stores import DIALECT, MeasuredStream, token
from tools.measurement.simulated_engine import SimulatedEngine

SGLANG_DIALECT = load_backend("sglang").dialect


class ProfileProbeTests(unittest.IsolatedAsyncioTestCase):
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
                    # Room for the 2 tokens only, so the probe cannot retry with more.
                    max_model_len=12,
                )

    def test_decode_cells_fit_each_cohort_in_the_kv_cache(self):
        cohorts = (1, 4, 16, 48, 256)
        self.assertEqual(decode_probe.decode_cells(8192, cohorts, 64, None), cohorts)
        self.assertEqual(decode_probe.decode_cells(512, cohorts, 64, 600_000), cohorts)
        # 256 streams of 4,160 tokens exceed 600,000. 115 streams fill 80% of it.
        self.assertEqual(decode_probe.decode_cells(4096, cohorts, 64, 600_000), (1, 4, 16, 48, 115))
        self.assertEqual(decode_probe.decode_cells(4096, (1, 4, 64, 256), 64, 70_000), (1, 4, 13))
        self.assertEqual(decode_probe.decode_cells(4096, (1, 16, 256), 64, 70_000), (1, 16))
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
        """A lost KV transfer fails one cohort."""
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
        """A 64-sequence engine with a large KV cache fits every cohort."""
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
        # 115 and 58 streams fill 80% of the cache at 4,096 and 8,192 input tokens.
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
                self.assertEqual(instance_probe.covered_decode_requests(samples), covered)

    async def test_a_kv_bound_cohort_that_cannot_complete_is_dropped(self):
        calls: list[tuple[int, int]] = []

        async def cohort(client, url, model, prompt, input_len, size, tokens, dialect):
            calls.append((input_len, size))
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
        async def cohort(client, url, model, prompt, input_len, size, tokens, dialect):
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
        async def cohort(client, url, model, prompt, input_len, size, tokens, dialect):
            return [(float(size), float(size * input_len), 0.01)] * (2 * size), {"cohort": size}

        # One 8,256-token stream fits 12,000 KV tokens and four exceed it.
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
        async def cohort(client, url, model, prompt, input_len, size, tokens, dialect):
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
        self.assertEqual(decode_probe._overlapping_tokens(overlapped, 64, None), 128)
        self.assertIsNone(decode_probe._overlapping_tokens(overlapped, 64, 100))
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

    async def test_decode_sweep_retries_a_briefly_overlapping_cohort_with_twice_the_tokens(self):
        calls: list[int] = []

        async def brief(client, url, model, prompt, input_len, state, observed, dialect, tokens):
            calls.append(tokens)
            state.setdefault("first_at", 0.0)
            if tokens < 128:
                state["last_join_at"] = 4.9
                state.setdefault("left_at", 5.0)
                return
            observed.extend((4.0, float(input_len), 0.01) for _ in range(2))

        evidence: list[dict[str, object]] = []
        with (
            patch.object(decode_probe, "make_prompt", AsyncMock(return_value=("p", 100))),
            patch.object(decode_probe, "_one_decode_stream", side_effect=brief),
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
        self.assertEqual(calls, [64] * 4 + [64] * 4 + [128] * 4)
        self.assertEqual([row["tokens"] for row in evidence], [128])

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
        """Each repeat is a pass over every cell."""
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
            (4096, 1): [0.010, 0.0108, 0.015],
        }
        levels = decode_probe.pass_levels(gaps)
        self.assertEqual([round(level, 6) for level in levels], [1.0, 1.08, 1.0])
        self.assertEqual(decode_probe.pass_levels({(512, 1): [0.01, 0.02]}), [1.0, 1.0])
        self.assertEqual(decode_probe.pass_levels({}), [])

    async def test_decode_sweep_measures_a_repeated_length_or_cohort_once(self):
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
