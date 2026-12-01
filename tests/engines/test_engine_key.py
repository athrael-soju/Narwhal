"""A tool's connection carries the engine key only after the engine process check."""

import asyncio
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from narwhal.config import SLO, EngineSpec, FleetConfig
from narwhal.diagnostics.check.engines import gate_model
from narwhal.diagnostics.check.report import Report
from narwhal.engines.client import EngineClient, EngineError, client_options
from narwhal.engines.engine_key import EngineKey
from narwhal.types import Role
from tests.wire import EngineWire

KEY = "synthetic-engine-key"
ENV = "NARWHAL_TEST_ENGINE_KEY"
BODY = {"model": "stub", "prompt": "x"}


class EngineKeyTests(unittest.IsolatedAsyncioTestCase):
    """Engines answer on loopback ports and record each request they get."""

    def setUp(self):
        # The process start each engine reports, by port, and whether it reports one.
        self.live = {}
        self.metrics = True
        # (port, path, keyed) for every request that reached an engine.
        self.seen = []
        self.wire = EngineWire(self.answer)
        self.addAsyncCleanup(self.wire.aclose)
        environment = patch.dict(os.environ, {ENV: KEY})
        environment.start()
        self.addCleanup(environment.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.profiles = Path(directory.name) / "profiles.json"

    def answer(self, request):
        keyed = request.headers.get("authorization") == f"Bearer {KEY}"
        self.seen.append((request.url.port, request.url.path, keyed))
        if request.url.path == "/version":
            return httpx.Response(200, json={"version": "1.0.0"})
        if request.url.path == "/metrics":
            start = self.live[request.url.port]
            text = f"process_start_time_seconds {start}\n" if self.metrics else ""
            return httpx.Response(200, text=text)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "stub"}]})
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"count": 1})
        return httpx.Response(200, json={})

    async def listen(self, start=100.0):
        """Serve an engine on a loopback port and return its base URL."""
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        self.addCleanup(listener.close)
        host, port = listener.getsockname()
        self.live[port] = start
        loop = asyncio.get_running_loop()
        served = set()

        async def accept():
            while True:
                sock, _ = await loop.sock_accept(listener)
                sock.setblocking(False)
                task = loop.create_task(self.wire._serve(sock, host, port))
                served.add(task)
                task.add_done_callback(served.discard)

        task = loop.create_task(accept())
        self.addCleanup(task.cancel)
        return f"http://{host}:{port}"

    def fleet(self, *urls, keyed=True):
        return FleetConfig(
            model="stub",
            slo=SLO(ttft_s=10.0, tpot_s=0.5),
            engines=[EngineSpec(f"e{index}", url, Role.PREFILL) for index, url in enumerate(urls)],
            profiles_path=self.profiles,
            engine_api_key_env=ENV if keyed else "",
        )

    def keyed(self):
        return [(port, path) for port, path, keyed in self.seen if keyed]

    async def test_a_tool_client_sends_the_key_only_to_the_process_its_first_check_found(self):
        url = await self.listen()
        port = httpx.URL(url).port
        key = EngineKey(self.fleet(url))
        async with key.client() as client:
            self.assertEqual((await client.get(f"{url}/v1/models")).status_code, 200)
        self.assertEqual(
            self.seen,
            [(port, "/version", False), (port, "/metrics", False), (port, "/v1/models", True)],
        )
        self.live[port] = 200.0
        async with key.client() as client:
            with self.assertRaisesRegex(httpx.ConnectError, "not the first checked one"):
                await client.get(f"{url}/v1/models")
        self.assertEqual(self.keyed(), [(port, "/v1/models")])

    async def test_a_tool_refuses_an_engine_whose_process_start_it_cannot_read(self):
        url = await self.listen()
        self.metrics = False
        async with EngineKey(self.fleet(url)).client() as client:
            with self.assertRaises(httpx.ConnectError) as refused:
                await client.get(f"{url}/v1/models")
        message = str(refused.exception)
        self.assertIn(f"{url}: engine identity unreadable", message)
        self.assertIn("no process_start_time_seconds", message)
        self.assertNotIn(KEY, message)
        self.assertEqual(self.keyed(), [])

    async def test_a_fleet_without_an_engine_key_checks_no_connection(self):
        url = await self.listen()
        key = EngineKey(self.fleet(url, keyed=False))
        self.assertIsNone(key.trust)
        async with key.client() as client:
            await client.get(f"{url}/v1/models")
        self.assertEqual(self.seen, [(httpx.URL(url).port, "/v1/models", False)])

    async def test_the_model_gate_sends_no_key_to_a_restarted_engine(self):
        url = await self.listen()
        port = httpx.URL(url).port
        cfg = self.fleet(url)
        key = EngineKey(cfg)
        report = Report()
        self.assertEqual(await gate_model(cfg, {"e0"}, report, key=key), set())
        self.assertEqual(report.failed, [])
        self.live[port] = 200.0
        report = Report()
        self.assertEqual(await gate_model(cfg, {"e0"}, report, key=key), {"e0"})
        self.assertEqual(report.failed, ["e0 /v1/models unreadable: ConnectError"])
        self.assertEqual(self.keyed(), [(port, "/v1/models")])

    async def test_a_tool_engine_client_sends_no_key_to_a_restarted_engine(self):
        url = await self.listen()
        port = httpx.URL(url).port
        cfg = self.fleet(url)
        key = EngineKey(cfg)
        for start, counted in ((100.0, True), (200.0, False)):
            self.live[port] = start
            client = EngineClient(**client_options(cfg), **key.engine_options())
            self.addAsyncCleanup(client.aclose)
            if counted:
                self.assertEqual(await client.token_count(url, BODY, 1.0, strict=True), 1)
            else:
                with self.assertRaisesRegex(EngineError, "not the first checked one"):
                    await client.token_count(url, BODY, 1.0, strict=True)
        self.assertEqual(self.keyed(), [(port, "/tokenize")])

    async def test_each_leg_of_a_paired_request_passes_the_check_of_the_engine_it_reaches(self):
        first, second = await self.listen(100.0), await self.listen(300.0)
        key = EngineKey(self.fleet(first, second))
        transport = key.transport(httpx.AsyncHTTPTransport())
        self.addAsyncCleanup(transport.aclose)
        own = httpx.Request("GET", f"{first}/v1/models", headers=key.headers)
        # A peer leg goes to the other engine with the extensions of the request it pairs.
        peer = httpx.Request(
            "GET", f"{second}/v1/models", headers=key.headers, extensions=own.extensions
        )
        for request in (own, peer):
            response = await transport.handle_async_request(request)
            await response.aread()
            await response.aclose()
        for url in (first, second):
            port = httpx.URL(url).port
            self.assertEqual(
                [(path, keyed) for at, path, keyed in self.seen if at == port],
                [("/version", False), ("/metrics", False), ("/v1/models", True)],
            )


if __name__ == "__main__":
    unittest.main()
