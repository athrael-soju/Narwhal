"""A router process over simulated engine processes keeps serving when an engine process dies.

The engine dies before it answers. Each request whose leg finds the dead engine retries once on the
engines left. The breaker ejects the dead engine.
"""

import json
import os
import signal
import sys
import tempfile
import unittest
from pathlib import Path

import httpx

from narwhal.serving.control_token import ROUTER_TOKEN_ENV
from tests import CONTROL_HEADERS, CONTROL_TOKEN
from tests.serving import test_control_token_processes as harness

# Consecutive connection failures that eject an engine, the router's default.
EJECT_AFTER = 3


class EngineLossTests(unittest.TestCase):
    """One prefill and one decode engine.

    The decode engine's process is killed before any request reaches it, so the first byte of each
    decode leg it gets never comes.
    """

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.processes = harness.Processes(self.root)
        self.addCleanup(self.processes.stop)
        engines, _ = harness.start_simulated_engines(
            self.processes, self.root, (("e0", "prefill"), ("e1", "decode"))
        )
        fleet = {
            **harness.FLEET,
            "model": "simulated",
            "engines": engines,
            "engine_contract": harness.CONTRACT,
            "engine": {"tokenize": False, "engine_api_key_env": harness.KEY_VARIABLE},
            "profiles": {"path": str(self.root / "profiles.json")},
            "serving": {"admission": "open", "retry_base_s": 0.001, "retry_cap_s": 0.001},
            "recovery": {
                "state_path": str(self.root / "state.json"),
                "eject_after": EJECT_AFTER,
            },
        }
        (self.root / "fleet.json").write_text(json.dumps(fleet))
        port = harness.free_port()
        router = self.processes.start(
            [
                *(sys.executable, "-m", "narwhal.cli"),
                *("--fleet", str(self.root / "fleet.json"), "--port", str(port)),
                *("--router-id", "primary", "--lease-path", str(self.root / "lease.json")),
                *("--journal", str(self.root / "journal.jsonl")),
            ],
            "router",
            {harness.KEY_VARIABLE: harness.ENGINE_KEY, ROUTER_TOKEN_ENV: CONTROL_TOKEN},
        )
        self.router = f"http://127.0.0.1:{port}"
        self.processes.wait_for(f"{self.router}/health", router, "router")
        harness.eventually(
            lambda: self.call("GET", "/ready").status_code == 200,
            "the router was not ready",
            lambda: self.processes.log("router"),
        )
        self.decode = next(p for p, _, name in self.processes.running if name == "e1")

    def call(self, method, path, **kwargs):
        kwargs.setdefault("timeout", harness.TIMEOUT_S)
        return httpx.request(method, self.router + path, **kwargs)

    def complete(self, n):
        return self.call(
            "POST",
            "/v1/completions",
            json={"model": "simulated", "prompt": f"request {n} " * 8, "max_tokens": 8},
        )

    def terminal_rows(self):
        lines = (self.root / "journal.jsonl").read_text().splitlines()
        return [row for row in map(json.loads, lines) if "terminal" in row and "rid" in row]

    def test_a_request_whose_engine_died_before_the_first_byte_retries_once_elsewhere(self):
        os.killpg(self.decode.pid, signal.SIGKILL)
        self.decode.wait(harness.TIMEOUT_S)
        for n in range(EJECT_AFTER + 1):
            with self.subTest(request=n):
                response = self.complete(n)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["choices"][0]["text"])
        rows = self.terminal_rows()
        self.assertEqual([row["terminal"] for row in rows], ["completed"] * (EJECT_AFTER + 1))
        # Each request that met the dead engine retried once, on the engine left.
        for row in rows[:EJECT_AFTER]:
            [failure] = row["attempt_failures"]
            self.assertEqual(
                (failure["phase"], failure["decode_iid"], failure["retry_reason"]),
                ("decode", "e1", "allowed"),
            )
            self.assertEqual(row["attempts"], 2)
        # The breaker ejected the dead engine, so the next request never tried it.
        self.assertEqual(rows[EJECT_AFTER]["attempt_failures"], [])
        state = self.call("GET", "/narwhal/state", headers=CONTROL_HEADERS).json()
        self.assertIn("e1", state["ejected"])


if __name__ == "__main__":
    unittest.main()
