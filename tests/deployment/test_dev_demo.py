import asyncio
import contextlib
import io
import json
import threading
from unittest.mock import patch

import httpx

from narwhal import command
from narwhal.dev import demo, lifecycle, target
from tests.deployment.chat_streams import chat_stream
from tests.deployment.test_dev_direct import DirectInstance
from tests.deployment.watch_fixtures import STATE, metrics


class Terminal(io.StringIO):
    def __init__(self) -> None:
        super().__init__()
        self.first_phase = threading.Event()

    def isatty(self) -> bool:
        return True

    def write(self, text: str) -> int:
        if "phase 1 of 2" in text:
            self.first_phase.set()
        return super().write(text)


class DemoTests(DirectInstance):
    def setUp(self):
        super().setUp()
        self.init()
        self.run_directory = self.root / "run-1"
        self.run_directory.mkdir()
        lifecycle.write(self.run_directory / "fleet.json", {"model": "served"})
        self.state("launched")
        self.bodies: list[dict] = []
        self.lock = threading.Lock()
        self.drawn = threading.Event()
        self.drawn.set()

    def state(self, phase: str) -> None:
        document = {"run": str(self.run_directory), "phase": phase, "processes": []}
        lifecycle.write(self.root / "lifecycle.json", document)

    def handle(self, request: httpx.Request) -> httpx.Response:
        # Holding the first request keeps phase 1 running until the view has drawn it.
        self.drawn.wait(10)
        body = json.loads(request.content)
        with self.lock:
            self.bodies.append(body)
        if body["max_tokens"] == demo.PROMPT_TOKENS and len(self.bodies) % 5 == 0:
            return httpx.Response(503, json={"error": {"code": "not_ready"}})
        return chat_stream(["Tok", "yo"], 2)

    def fetch(self, url: str):
        return STATE, metrics(10, 400, (4, 10, 10))

    def run_demo(self, out=None) -> dict:
        with patch.object(demo, "RETRY_PAUSE_S", 0.0):
            return demo.run(
                self.root,
                seconds=0.2,
                concurrency=3,
                interval=0.01,
                fetch=self.fetch,
                transport=httpx.MockTransport(self.handle),
                out=out or io.StringIO(),
                sleep=lambda seconds: None,
            )

    def test_long_replies_then_long_prompts_and_the_roles_they_leave(self):
        result = self.run_demo()
        self.assertEqual(result["status"], "completed")
        replies, prompts = result["phases"]
        self.assertEqual((replies["name"], prompts["name"]), ("long replies", "long prompts"))
        self.assertGreater(replies["requests"], 0)
        self.assertGreater(prompts["requests"], 0)
        self.assertEqual(replies["failed"], 0)
        self.assertGreater(prompts["failed"], 0)
        self.assertEqual(result["requests"], len(self.bodies))
        self.assertEqual(result["failed"], prompts["failed"])
        self.assertEqual(result["split"], {"prefill": 1, "decode": 3})
        self.assertEqual(result["role_switches"], 7)
        first, last = self.bodies[0], self.bodies[-1]
        self.assertEqual(first["max_tokens"], demo.REPLY_TOKENS)
        self.assertEqual(first["model"], "served")
        self.assertEqual(last["max_tokens"], demo.PROMPT_TOKENS)
        self.assertEqual(last["messages"][0]["content"], demo.LONG_PROMPT)
        self.assertGreater(len(demo.LONG_PROMPT.split()), 400)

    def test_a_terminal_shows_the_live_view_with_the_load_until_it_settles(self):
        out = Terminal()
        self.drawn = out.first_phase
        with patch.object(demo, "SETTLE_S", 0.0):
            result = self.run_demo(out)
        drawn = out.getvalue()
        self.assertEqual(result["status"], "completed")
        for text in ("narwhal dev demo", "phase 1 of 2: long replies", "3 in flight"):
            self.assertIn(text, drawn)
        self.assertIn("\x1b[?1049l", drawn)

    def test_the_demo_needs_a_launched_instance_and_positive_settings(self):
        with self.assertRaisesRegex(ValueError, "must be positive"):
            demo.run(self.root, seconds=0)
        self.state("stopped")
        with self.assertRaisesRegex(ValueError, "requires a launched instance"):
            demo.run(self.root)
        with self.assertRaises(SystemExit) as stopped:
            command._main(["dev", "demo", "--run", str(self.root), "--concurrency", "0"])
        self.assertEqual(stopped.exception.code, 2)

    def demo_command(self, *flags, prepared=True, status="ready"):
        """Run the command with the local target faked. Return the code and the fakes."""
        outcome = {"status": "completed", "failed": self.failed, "requests": 9}
        fleet = object()
        with (
            patch.object(lifecycle, "status", return_value={"status": status}),
            patch.object(target, "init") as init,
            patch.object(target, "load", return_value=fleet),
            patch.object(target, "prepared", return_value=prepared),
            patch.object(target, "run") as started,
            patch.object(demo, "run", return_value=outcome) as ran,
            contextlib.redirect_stderr(io.StringIO()) as errors,
        ):
            code = command._main(["dev", "demo", "--run", str(self.root), *flags])
        return code, init, started, ran, errors.getvalue()

    def test_the_command_writes_the_fleet_file_starts_the_fleet_and_fails_on_failed_requests(
        self,
    ):
        self.state("stopped")
        self.failed = 2
        code, init, started, ran, errors = self.demo_command(
            "--phase-seconds", "5", "--engine-count", "3", "--accelerator", "none", status="stopped"
        )
        init.assert_called_once_with(
            self.root, template_name=None, local={"accelerator": "none", "engineCount": 3}
        )
        started.assert_called_once()
        self.assertEqual(started.call_args.args[1], self.root)
        self.assertEqual(ran.call_args.kwargs["seconds"], 5.0)
        self.assertEqual(code, 1)
        self.assertIn("starting the fleet", errors)

    def test_the_command_exercises_a_fleet_that_is_up(self):
        (self.root / target.FLEET_FILE).write_text("written by init")
        self.failed = 0
        code, init, started, _, _ = self.demo_command()
        init.assert_not_called()
        started.assert_not_called()
        self.assertEqual(code, 0)
        code, _, started, _, _ = self.demo_command(prepared=False)
        started.assert_called_once()
        self.assertEqual(code, 0)

    def test_the_command_starts_a_fleet_whose_processes_ended_since_it_was_ready(self):
        (self.root / target.FLEET_FILE).write_text("written by init")
        self.state("ready")
        self.failed = 0
        code, _, started, _, _ = self.demo_command(status="degraded")
        started.assert_called_once()
        self.assertEqual(code, 0)

    def test_cancelling_the_load_ends_the_requests_in_flight(self):
        arrived = threading.Event()

        async def hang(request):
            arrived.set()
            await asyncio.sleep(60)

        load = demo.Load("http://router.test", "served", {}, 60.0, 2, httpx.MockTransport(hang))
        sender = threading.Thread(target=load.run, daemon=True)
        sender.start()
        self.assertTrue(arrived.wait(5))
        load.cancel()
        sender.join(5)
        self.assertFalse(sender.is_alive())
        self.assertIsNone(load.error)
        self.assertTrue(load.done.is_set())

    def test_the_command_reports_the_demo_as_one_json_result(self):
        (self.root / target.FLEET_FILE).write_text("written by init")
        sent = demo.run

        def run(root, **settings):
            settings.update(fetch=self.fetch, transport=httpx.MockTransport(self.handle))
            return sent(root, **{**settings, "seconds": 0.2})

        with (
            patch.object(lifecycle, "status", return_value={"status": "ready"}),
            patch.object(target, "load", return_value=object()),
            patch.object(target, "prepared", return_value=True),
            patch.object(demo, "RETRY_PAUSE_S", 0.0),
            patch.object(demo, "run", side_effect=run),
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = command.main(["--format", "json", "dev", "demo", "--run", str(self.root)])
        document = json.loads(output.getvalue().strip().splitlines()[-1])
        self.assertEqual(code, document["exit_code"], document)
        self.assertEqual(document["data"]["status"], "completed")
        self.assertEqual(document["data"]["requests"], len(self.bodies))

    def test_the_command_leaves_an_existing_fleet_file_to_its_own_settings(self):
        (self.root / target.FLEET_FILE).write_text("written by init")
        self.failed = 0
        code, init, started, ran, errors = self.demo_command("--engine-count", "3")
        self.assertEqual(code, 2)
        self.assertIn("already sets the fleet", errors)
        init.assert_not_called()
        started.assert_not_called()
        ran.assert_not_called()
