import asyncio
import contextlib
import io
import itertools
import json
from pathlib import Path
from unittest.mock import patch

import httpx

from narwhal.dev import ask, cli, lifecycle
from tests.deployment.test_dev_direct import DirectInstance


def chat_stream(texts: list[str], tokens: int | None, rid: str = "rid-1") -> httpx.Response:
    frames = [{"choices": [{"index": 0, "delta": {"content": text}}]} for text in texts]
    frames.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
    if tokens is not None:
        frames.append({"choices": [], "usage": {"completion_tokens": tokens}})
    wire = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)
    return httpx.Response(
        200,
        text=wire + "data: [DONE]\n\n",
        headers={"content-type": "text/event-stream", "x-request-id": rid},
    )


class AskTests(DirectInstance):
    def setUp(self):
        super().setUp()
        self.init()
        self.run_directory = self.root / "run-1"
        self.run_directory.mkdir()
        lifecycle.write(self.run_directory / "fleet.json", {"model": "served"})
        self.state("launched")
        self.bodies: list[dict] = []
        self.replies: list[httpx.Response] = []

    def state(self, phase: str) -> None:
        document = {"run": str(self.run_directory), "phase": phase, "processes": []}
        lifecycle.write(self.root / "lifecycle.json", document)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content))
        return self.replies.pop(0) if self.replies else chat_stream(["Tok", "yo"], 2)

    def ask(self, **settings) -> dict:
        return ask.run(self.root, transport=httpx.MockTransport(self.handle), **settings)

    def test_one_prompt_decodes_greedily_and_repeated_prompts_sample(self):
        self.ask(prompt="What is the capital of France?")
        self.assertEqual(self.bodies[-1]["temperature"], 0)
        self.ask(repeat=2)
        self.assertNotIn("temperature", self.bodies[-1])
        template = lifecycle.read(self.root / "template.json")
        lifecycle.write(self.root / "template.json", {**template, "request": {"temperature": 0.7}})
        self.ask(prompt="What is the capital of France?")
        self.assertEqual(self.bodies[-1]["temperature"], 0.7)

    def test_one_prompt_reports_the_reply_its_timing_and_the_engines_of_each_leg(self):
        rows = [
            {"event": "controller_decision"},
            {"rid": "rid-1", "prefill_iid": "n1", "decode_iid": "n3"},
        ]
        # A line the router is still writing ends the file.
        (self.run_directory / "journal.jsonl").write_text(
            "[]\n" + "".join(json.dumps(row) + "\n" for row in rows) + '{"rid": "rid-'
        )
        self.state("degraded")
        result = self.ask(prompt="What is the capital of Japan?", max_tokens=16)
        self.assertEqual(
            (result["status"], result["reply"], result["output_tokens"]), ("answered", "Tokyo", 2)
        )
        self.assertEqual(result["engines"], {"prefill": "n1", "decode": "n3"})
        self.assertGreater(result["tokens_per_second"], 0)
        [body] = self.bodies
        self.assertEqual(
            body,
            {
                "temperature": 0,
                "chat_template_kwargs": {"enable_thinking": False},
                "model": "served",
                "messages": [{"role": "user", "content": "What is the capital of Japan?"}],
                "max_tokens": 16,
                "stream": True,
                "stream_options": {"include_usage": True},
            },
        )

    def test_the_client_times_the_first_output_and_the_interval_between_tokens(self):
        def timed(reply: httpx.Response, start: float = 0.0) -> ask.Answer:
            ticks = itertools.count(start, 0.5)

            async def one() -> ask.Answer:
                transport = httpx.MockTransport(lambda request: reply)
                async with httpx.AsyncClient(transport=transport) as client:
                    return await ask.ask(client, "http://router", {}, clock=lambda: next(ticks))

            return asyncio.run(one())

        # The clock reads 0 at the start, then 0.5, 1.0 and 1.5 at the three chunks of text.
        answer = timed(chat_stream(["a", "b", "c"], 5))
        self.assertEqual((answer.ttft_s, answer.tpot_s, answer.output_tokens), (0.5, 0.25, 5))
        self.assertEqual(answer.text, "abc")
        # A first chunk at clock zero still marks the first token.
        self.assertEqual(timed(chat_stream(["a", "b", "c"], 5), start=-0.5).tpot_s, 0.25)
        one_chunk = timed(chat_stream(["abc"], 5))
        self.assertEqual((one_chunk.ttft_s, one_chunk.tpot_s), (0.5, None))
        self.assertIsNone(timed(chat_stream(["a", "b"], None)).tpot_s)

    def test_a_broken_stream_is_a_failed_request(self):
        def answer(text: str) -> ask.Answer:
            async def one() -> ask.Answer:
                reply = httpx.Response(200, text=text, headers={"x-request-id": "r"})
                transport = httpx.MockTransport(lambda request: reply)
                async with httpx.AsyncClient(transport=transport) as client:
                    return await ask.ask(client, "http://router", {})

            return asyncio.run(one())

        refused = answer('data: {"error": {"message": "engine failed"}}\n\n')
        self.assertEqual((refused.ok, refused.error), (False, '{"message": "engine failed"}'))
        torn = answer('data: {"choices": [{"delta": {"content": "a"\n\n')
        self.assertFalse(torn.ok)
        self.assertIn("JSONDecodeError", torn.error)
        odd = answer('data: {"choices": [3, {"delta": 4}, {"delta": {"content": "x"}}]}\n\n')
        self.assertEqual((odd.ok, odd.text), (True, "x"))

    def test_many_prompts_report_the_spread_the_throughput_and_the_failures(self):
        self.replies = [httpx.Response(503, text="busy"), chat_stream(["x"], None)]
        inflight = peak = 0

        async def handle(request: httpx.Request) -> httpx.Response:
            nonlocal inflight, peak
            inflight += 1
            peak = max(peak, inflight)
            await asyncio.sleep(0.01)
            inflight -= 1
            return self.handle(request)

        result = ask.run(self.root, transport=httpx.MockTransport(handle), repeat=14, concurrency=4)
        self.assertEqual(peak, 4)
        self.assertEqual(result["replies_without_token_count"], 1)
        self.assertEqual(
            (result["status"], result["requests"], result["failed"], result["concurrency"]),
            ("completed", 14, 1, 4),
        )
        self.assertEqual(result["errors"], ["HTTP 503: busy"])
        self.assertEqual(set(result["ttft_s"]), {"p50", "p95"})
        self.assertGreater(result["output_tokens_per_second"], 0)
        prompts = [body["messages"][0]["content"] for body in self.bodies]
        self.assertEqual(sorted(prompts), sorted([*ask.PROMPTS, *ask.PROMPTS[:2]]))
        with patch.object(ask, "run", return_value=result):
            arguments = ["dev", "ask", "--run", str(self.root), "--repeat", "14"]
            self.assertEqual(cli._main(arguments), 1)

    def test_repeat_sends_the_given_prompt_and_rounds_its_figures(self):
        result = self.ask(prompt="Name a colour.", repeat=3)
        self.assertEqual((result["status"], result["requests"]), ("completed", 3))
        self.assertEqual(
            [body["messages"][0]["content"] for body in self.bodies], ["Name a colour."] * 3
        )
        for value in (result["seconds"], result["ttft_s"]["p50"], result["requests_per_second"]):
            self.assertEqual(value, round(value, 4))

    def test_replies_with_no_token_count_give_no_token_throughput(self):
        self.replies = [chat_stream(["x"], None) for _ in range(3)]
        result = self.ask(repeat=3)
        self.assertEqual(
            (result["output_tokens_per_second"], result["replies_without_token_count"]), (None, 3)
        )
        self.assertEqual(result["tpot_s"], {"p50": None, "p95": None})

    def test_the_spread_uses_nearest_rank_percentiles(self):
        values = [float(value) for value in range(1, 21)]
        self.assertEqual((ask.percentile(values, 0.5), ask.percentile(values, 0.95)), (10.0, 19.0))
        self.assertEqual(ask.percentile([3.0], 0.95), 3.0)
        self.assertIsNone(ask.percentile([], 0.5))

    def test_ask_needs_a_launched_instance_and_one_kind_of_request(self):
        for settings, message in (
            ({}, "give a prompt, --repeat for the built-in prompts, or both"),
            ({"repeat": 0}, "must be positive"),
            ({"prompt": "x", "max_tokens": 0}, "must be positive"),
        ):
            with self.subTest(settings=settings), self.assertRaisesRegex(ValueError, message):
                self.ask(**settings)
        self.state("stopped")
        with self.assertRaisesRegex(
            ValueError, "requires a launched instance; this one is stopped"
        ):
            self.ask(prompt="x")
        for arguments in (
            [],
            ["--repeat", "0"],
            ["x", "--max-tokens", "0"],
        ):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit) as stopped:
                cli._main(["dev", "ask", "--run", str(self.folder / "absent"), *arguments])
            self.assertEqual(stopped.exception.code, 2)
        # The retired --instance names its replacement.
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            code = cli._main(["dev", "ask", "--instance", str(self.root), "x"])
        self.assertEqual(code, 2)
        self.assertIn(
            f"--instance is retired; name the run directory with --run {self.root}",
            errors.getvalue(),
        )

    def test_a_failed_single_request_fails_the_command(self):
        self.replies = [httpx.Response(429, text="refused")]
        with self.assertRaisesRegex(lifecycle.LifecycleOperationError, "HTTP 429: refused"):
            self.ask(prompt="x")

    def test_a_request_with_no_journal_row_names_no_engine(self):
        with patch.object(ask, "JOURNAL_WAIT_S", 0.0):
            for rid in (None, "rid-9"):
                self.assertEqual(
                    ask._legs(Path("/nonexistent"), rid), {"prefill": None, "decode": None}
                )
