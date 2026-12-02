"""How the profile probe builds prompts and measures prefill against the live context."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from narwhal.profiling.probe import prefill as prefill_probe
from narwhal.profiling.probe.engine import engine_context_limit, make_prompt
from narwhal.profiling.probe.prefill import probe_prefill
from narwhal.profiling.probe.sweep import Sweep, bounded_sweep, load_sequence_limits
from tests.profiling.probe_stores import DIALECT


class ProfileProbeTests(unittest.IsolatedAsyncioTestCase):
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
