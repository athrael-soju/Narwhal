"""A router app over simulated engines, for HTTP accounting tests."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from narwhal.serving.app import create_app
from narwhal.serving.router.routing import NarwhalRouter
from tests.fixtures import fleet
from tests.wire import engine_transports


class HttpHarness(unittest.IsolatedAsyncioTestCase):
    """Requests traverse ingress and the real router against a local HTTP transport."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cfg = fleet(self.root)
        self.cfg.tokenize = False
        self.cfg.admission = "open"
        self.calls = []
        self.prefill_statuses = []
        self.decode_frames = [
            {"choices": [{"index": 0, "text": "x", "token_ids": [1], "finish_reason": "length"}]},
        ]
        self.decode_statuses = []
        self.blocked = None
        self.started = asyncio.Event()

    async def engine(self, request):
        """Record upstream headers and serve a producer descriptor or decode stream."""
        body = json.loads(request.content)
        self.calls.append((dict(request.headers), body))
        if (body.get("kv_transfer_params") or {}).get("do_remote_decode"):
            self.started.set()
            if self.blocked is not None:
                await self.blocked.wait()
            status = self.prefill_statuses.pop(0) if self.prefill_statuses else 200
            return httpx.Response(
                status,
                json={"kv_transfer_params": {"remote_engine_id": "e0", "remote_block_ids": [0]}},
            )
        if self.decode_statuses:
            return httpx.Response(self.decode_statuses.pop(0), text="engine busy")
        wire = "".join("data: " + json.dumps(frame) + "\n\n" for frame in self.decode_frames)
        return httpx.Response(200, text=wire + "data: [DONE]\n\n")

    def transports(self):
        """Return the control-pool transport and data-leg dial for the engine handler."""
        return engine_transports(self.engine)

    def client(self):
        """Create the app and register cleanup for its journal, engine client and HTTP client."""

        def router(*args, **kwargs):
            return NarwhalRouter(*args, **self.transports(), **kwargs)

        with patch("narwhal.serving.app.NarwhalRouter", side_effect=router):
            app = create_app(self.cfg, journal_path=self.root / "journal.jsonl")
        self.router = app.state.router
        self.router.lifecycle.process_starts = {spec.iid: 100 for spec in self.cfg.engines}
        self.router.lifecycle.identities_ready = True
        self.router.journal.open()
        self.addCleanup(self.router.journal.close)
        self.addAsyncCleanup(self.router.engines.aclose)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://router")
        self.addAsyncCleanup(client.aclose)
        return client

    async def post(self, client, **kwargs):
        """Submit one ordinary completion through HTTP."""
        return await client.post(
            "/v1/completions",
            json={"model": self.cfg.model, "prompt": "hello", "max_tokens": 1, "stream": False},
            **kwargs,
        )

    def terminal_rows(self):
        """Read original request rows from the flushed journal."""
        return [
            row
            for line in (self.root / "journal.jsonl").read_text().splitlines()
            if "terminal" in (row := json.loads(line)) and "rid" in row
        ]

    def assert_released(self):
        """Every original request releases ingress, active and scheduler reservations."""
        self.assertEqual(self.router.inflight, 0)
        self.assertEqual(self.router.ingress_inflight, 0)
        self.assertFalse(self.router.monitor.waiting)
