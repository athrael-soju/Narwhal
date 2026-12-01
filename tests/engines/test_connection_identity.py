"""A connection to an attested engine carries the engine key only after an identity check."""

import asyncio
import socket
import unittest

import httpx

from narwhal.engines.client import EngineClient, EngineError
from narwhal.engines.trust import EngineTrust, connection_hooks
from tests.wire import EngineWire, vllm_engine

KEY = "synthetic-engine-key"
BODY = {"model": "stub", "prompt": "x"}


class ConnectionIdentityTests(unittest.IsolatedAsyncioTestCase):
    """The engine at one address answers on real connections and records each request."""

    def setUp(self):
        # The process start the engine's identity read reports, and the reads made.
        self.live = 100.0
        self.reads = 0
        # (path, keyed, connection header) for every request that reached the engine.
        self.seen = []
        self.refused = []
        self.wire = EngineWire(self.answer)
        self.addAsyncCleanup(self.wire.aclose)

    def answer(self, request):
        keyed = request.headers.get("authorization") == f"Bearer {KEY}"
        self.seen.append((request.url.path, keyed, request.headers.get("connection")))
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"count": 1})
        return httpx.Response(200, json={})

    async def process_start(self, url):
        self.reads += 1
        await asyncio.sleep(0)
        return self.live

    def client(self, url, *, trusted=True, transport=None):
        self.trust = EngineTrust(attested=True)
        if trusted:
            self.trust.grant(url, 100.0)
        client = EngineClient(
            **vllm_engine(),
            model="stub",
            engine_api_key=KEY,
            transport=transport,
            dial=self.wire.dial,
            trust=self.trust,
            on_refused=self.refused.append,
            process_start=self.process_start,
        )
        self.addAsyncCleanup(client.aclose)
        return client

    async def listen(self):
        """Serve the engine on a loopback port for the HTTP client and return its base URL."""
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        self.addCleanup(listener.close)
        host, port = listener.getsockname()
        loop = asyncio.get_running_loop()
        self.connections = 0
        served = set()

        async def accept():
            while True:
                sock, _ = await loop.sock_accept(listener)
                sock.setblocking(False)
                self.connections += 1
                task = loop.create_task(self.wire._serve(sock, host, port))
                served.add(task)
                task.add_done_callback(served.discard)

        task = loop.create_task(accept())
        self.addCleanup(task.cancel)
        return f"http://{host}:{port}"

    async def test_a_data_connection_carries_the_key_once_the_engine_runs_the_attested_process(
        self,
    ):
        client = self.client("http://engine:8000")
        for _ in range(2):
            self.assertEqual(
                await client.token_count("http://engine:8000", BODY, 1.0, strict=True), 1
            )
        self.assertEqual([keyed for _, keyed, _ in self.seen], [True, True])
        # The second request reused the checked connection.
        self.assertEqual((len(self.wire.dials), self.reads), (1, 1))

    async def test_a_restarted_engine_gets_no_key_on_a_new_data_connection(self):
        client = self.client("http://engine:8000")
        self.live = 200.0
        with self.assertRaisesRegex(EngineError, "not the attested one"):
            await client.token_count("http://engine:8000", BODY, 1.0, strict=True)
        self.assertEqual(self.seen, [])
        self.assertFalse(self.trust.allows("http://engine:8000"))
        self.assertEqual(self.refused, ["http://engine:8000"])

    async def test_a_connection_opened_without_the_key_is_checked_before_it_carries_it(self):
        client = self.client("http://engine:8000", trusted=False)
        await client.token_count("http://engine:8000", BODY, 1.0, strict=True)
        self.assertEqual([keyed for _, keyed, _ in self.seen], [False])
        self.trust.grant("http://engine:8000", 100.0)
        self.live = 200.0
        with self.assertRaises(EngineError):
            await client.token_count("http://engine:8000", BODY, 1.0, strict=True)
        self.assertEqual([keyed for _, keyed, _ in self.seen], [False])
        self.assertEqual(self.reads, 1)

    async def test_connections_opened_before_a_check_starts_share_it(self):
        client = self.client("http://engine:8000")
        loop = asyncio.get_running_loop()
        opened = loop.time()
        await asyncio.gather(*(client._vouch("http://engine:8000", opened) for _ in range(3)))
        self.assertEqual(self.reads, 1)
        await client._vouch("http://engine:8000", loop.time())
        self.assertEqual(self.reads, 2)

    async def test_a_control_connection_carries_the_key_once_the_engine_runs_the_attested_process(
        self,
    ):
        url = await self.listen()
        client = self.client(url)
        self.assertTrue(await client.healthy(url))
        self.assertEqual(await client._calls.get(url, "/staged", timeout_s=1.0), {})
        self.assertEqual(
            [(path, keyed) for path, keyed, _ in self.seen], [("/health", False), ("/staged", True)]
        )
        # The keyed request reused the connection the health check opened and checked.
        self.assertEqual((self.connections, self.reads), (1, 1))

    async def test_a_restarted_engine_gets_no_key_on_a_new_control_connection(self):
        url = await self.listen()
        client = self.client(url)
        self.live = 200.0
        with self.assertRaisesRegex(httpx.ConnectError, "not the attested one"):
            await client._calls.get(url, "/staged", timeout_s=1.0)
        self.assertEqual(self.seen, [])
        self.assertFalse(self.trust.allows(url))
        self.assertEqual(self.refused, [url])

    async def test_a_control_request_to_an_untrusted_engine_leaves_no_connection_open(self):
        url = await self.listen()
        client = self.client(url, trusted=False)
        self.assertTrue(await client.healthy(url))
        self.trust.grant(url, 100.0)
        self.assertEqual(await client._calls.get(url, "/staged", timeout_s=1.0), {})
        self.assertEqual(self.seen, [("/health", False, "close"), ("/staged", True, "keep-alive")])
        self.assertEqual((self.connections, self.reads), (2, 1))

    async def test_a_lifecycle_client_checks_each_connection_it_opens(self):
        url = await self.listen()
        client = self.client(url)
        self.live = 200.0
        async with httpx.AsyncClient(
            headers=client._auth(None, url), event_hooks={"request": [client.request_hook(url)]}
        ) as lifecycle:
            with self.assertRaisesRegex(httpx.ConnectError, "not the attested one"):
                await lifecycle.post(f"{url}/switch", json={})
        self.assertEqual(self.seen, [])

    async def test_a_client_under_connection_hooks_sends_nothing_on_a_connection_that_fails(self):
        url = await self.listen()
        passed = []

        async def check():
            if not passed:
                raise httpx.ConnectError("another engine process")

        async with httpx.AsyncClient(event_hooks=connection_hooks(check)) as client:
            with self.assertRaisesRegex(httpx.ConnectError, "another engine process"):
                await client.get(f"{url}/metrics", headers={"authorization": f"Bearer {KEY}"})
            self.assertEqual(self.seen, [])
            passed.append(True)
            await client.get(f"{url}/metrics", headers={"authorization": f"Bearer {KEY}"})
        self.assertEqual([(path, keyed) for path, keyed, _ in self.seen], [("/metrics", True)])
