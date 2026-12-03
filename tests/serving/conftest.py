"""Build router apps in process and serve them from fake engines."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
from collections.abc import AsyncIterator, Callable, Iterable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from narwhal.config import SLO, EngineSpec, FleetConfig
from narwhal.engines.client import EngineClient, client_options
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.serving.app import create_app
from narwhal.types import Role

MODEL = "test-model"
TOKEN = "ab" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}
# The KV handoff descriptor of a vLLM NIXL prefill reply.
DESCRIPTOR = {"remote_engine_id": "p0-engine", "remote_block_ids": [0, 1]}
PREFILLED = {"choices": [{"index": 0, "text": "", "kv_transfer_params": DESCRIPTOR}]}
# A reply that never comes.
HANG = "hang"

# A reply is `(status, body)`, `None` to close the connection, `HANG`, or an event to await
# before the default reply. A body list stops sending at a `HANG` part. The default reply is
# the prefill descriptor for a prefill leg and two tokens for a decode leg.
Reply = tuple[int, Any] | asyncio.Event | str | None


def chunk(text: str, token_id: int, *, chat: bool = False, **fields: Any) -> dict[str, Any]:
    """Build one streamed chunk that carries a token."""
    choice: dict[str, Any] = {"index": 0, "token_ids": [token_id], **fields}
    choice["delta" if chat else "text"] = {"content": text} if chat else text
    return {"id": "cmpl-1", "choices": [choice]}


def sse(*events: Any, done: bool = True) -> bytes:
    """Build an engine event stream that ends with `[DONE]`."""
    lines = [f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events]
    return "".join([*lines, "data: [DONE]\n\n" if done else ""]).encode()


def decoded(*texts: str, chat: bool = False) -> tuple[int, bytes]:
    """Build a decode reply with one token per text."""
    return 200, sse(*(chunk(t, i, chat=chat) for i, t in enumerate(texts)))


class Engines:
    """Answer engine requests with the replies queued for each host."""

    def __init__(self) -> None:
        self.queued: dict[str, list[Reply]] = {}
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.refused: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._arrival = asyncio.Event()

    def queue(self, host: str, *replies: Reply) -> None:
        self.queued.setdefault(host, []).extend(replies)

    def legs(self, host: str) -> list[dict[str, Any]]:
        """Collect the request bodies `host` received."""
        return [body for seen, _, body in self.requests if seen == host]

    async def arrived(self, count: int) -> None:
        """Wait for the engines to receive `count` requests."""
        while len(self.requests) < count:
            self._arrival.clear()
            await self._arrival.wait()

    async def _reply(self, host: str, path: str, body: dict[str, Any]) -> Reply:
        key = next((k for k in (f"{host}{path}", host) if self.queued.get(k)), None)
        reply = self.queued[key].pop(0) if key else "default"
        if reply == HANG:
            await asyncio.Event().wait()
        if isinstance(reply, asyncio.Event):
            await reply.wait()
        elif reply != "default":
            return reply
        if body.get("stream"):
            return decoded("Hel", "lo", chat=path.endswith("/chat/completions"))
        return 200, PREFILLED

    async def http(self, request: httpx.Request) -> httpx.Response:
        """Answer an engine control call from the mock transport."""
        host, path = request.url.host, request.url.path
        body = json.loads(request.content) if request.content else {}
        self.requests.append((host, path, body))
        self._arrival.set()
        reply = await self._reply(host, path, body)
        if not isinstance(reply, tuple):
            raise httpx.ConnectError(f"{host} closed the connection", request=request)
        status, payload = reply
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return httpx.Response(status, content=raw)

    async def dial(self, host: str, port: int) -> socket.socket:
        if host in self.refused:
            raise ConnectionRefusedError(f"{host} refused")
        ours, theirs = socket.socketpair()
        ours.setblocking(False)
        theirs.setblocking(False)
        task = asyncio.get_running_loop().create_task(self._serve(host, theirs))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return ours

    async def _serve(self, host: str, sock: socket.socket) -> None:
        reader, writer = await asyncio.open_connection(sock=sock)
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
                _, path, _ = head[0].split(" ")
                fields = dict(line.split(": ", 1) for line in head[1:] if line)
                body = json.loads(await reader.readexactly(int(fields["content-length"])))
                self.requests.append((host, path, body))
                self._arrival.set()
                reply = await self._reply(host, path, body)
                if not isinstance(reply, tuple):
                    return
                status, payload = reply
                parts = payload if isinstance(payload, list) else [payload]
                raw = [p if isinstance(p, bytes | str) else json.dumps(p).encode() for p in parts]
                size = sum(len(p) for p in raw if p != HANG) + (HANG in raw)
                writer.write(f"HTTP/1.1 {status} X\r\ncontent-length: {size}\r\n\r\n".encode())
                for part in raw:
                    if part == HANG:
                        await writer.drain()
                        await asyncio.Event().wait()
                    writer.write(part.encode() if isinstance(part, str) else part)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


class FakeLease:
    """Hold a router lease that is valid or expired."""

    def __init__(self, *, valid: bool) -> None:
        self.holder = "router-a"
        self.epoch = 4
        self.owned = valid
        self.released = False
        self._valid = valid

    def valid(self) -> bool:
        return self._valid

    def serving_delay(self) -> float:
        return 0.0

    def read(self) -> None:
        return None

    def claim(self) -> bool:
        return self._valid

    def renew(self) -> bool:
        return self._valid

    def release(self) -> None:
        self.released = True
        self._valid = False


def hold(router: Any, state: str) -> None:
    """Put `router` in the named readiness state."""
    if state == "standby":
        router.standby = True
    elif state == "fenced":
        router.standby = True
        router.failover_blocked = "lease renewal failed"
    elif state == "wave":
        router.lifecycle_blocked = "whole-wave drain w1"
    elif state == "degraded":
        router.monitoring.fail("health", RuntimeError("no answer"))
        router.monitoring.finish_pass(1)
    elif state == "no-engines":
        for iid in router.membership.ids:
            router.scheduler.eject(iid, "test")
    elif state == "stopping":
        router.stopping = True
    else:
        raise ValueError(state)


def profile(iid: str) -> Profile:
    """Build a nominal engine profile with a 10 ms prefill."""
    return Profile(
        iid,
        ttft_a=0.0,
        ttft_b=0.0001,
        ttft_c=0.01,
        tpot_slope=1e-6,
        tpot_intercept=0.01,
        nominal=True,
        decode_min_requests=1,
        decode_max_requests=8,
        decode_min_kv_tokens=1,
        decode_max_kv_tokens=100_000,
        decode_fit_mape=0.01,
        decode_cv_mape=0.01,
    )


@pytest.fixture
def make_config(tmp_path: Path) -> Callable[..., FleetConfig]:
    """Build fleet configs and store a profile for each engine."""

    def make(
        engines: Iterable[tuple[str, Role]] = (("p0", Role.PREFILL), ("d0", Role.DECODE)),
        *,
        pin: bool = False,
        **fields: Any,
    ) -> FleetConfig:
        specs = [EngineSpec(iid, f"http://{iid}:8000", role, pin=pin) for iid, role in engines]
        store = ProfileStore(tmp_path / "profiles.json", load=False)
        for spec in specs:
            store.put(profile(spec.iid))
        settings: dict[str, Any] = {
            "tokenize": False,
            "admission": "open",
            "profiles_path": tmp_path / "profiles.json",
            "state_path": tmp_path / "state.json",
            **fields,
        }
        return FleetConfig(model=MODEL, engines=specs, slo=SLO(ttft_s=2.0, tpot_s=0.1), **settings)

    return make


@pytest.fixture(scope="session", autouse=True)
def warm_router(tmp_path_factory: pytest.TempPathFactory) -> None:
    """Build one router app before the tests run."""
    # The first build in a process compiles the route models and takes seconds under load.
    tmp = tmp_path_factory.mktemp("warm")
    cfg = FleetConfig(model=MODEL, engines=[EngineSpec("e0", "http://e0:8000")], slo=SLO(2.0, 0.1))
    create_app(cfg, journal_path=tmp / "journal.jsonl", control_token=TOKEN)


@pytest.fixture
def engines() -> Engines:
    """Fake engines for the routers that `build` makes."""
    return Engines()


@pytest.fixture
def build(
    make_config: Callable[..., FleetConfig],
    engines: Engines,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., FastAPI]:
    """Build router apps that dial the fake engines."""
    # Loading the CA bundle takes most of an app build. The fake engines use no TLS.
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))

    def build(config: FleetConfig | None = None, **options: Any) -> FastAPI:
        cfg = config or make_config()
        app = create_app(
            cfg, journal_path=tmp_path / "journal.jsonl", control_token=TOKEN, **options
        )
        router = app.state.router
        router.journal.open()
        router.engines = EngineClient(
            **client_options(cfg),
            transport=httpx.MockTransport(engines.http),
            dial=engines.dial,
            trust=router.trust,
        )
        return app

    return build


@pytest.fixture
async def connect(
    build: Callable[..., FastAPI], engines: Engines
) -> AsyncIterator[Callable[..., Any]]:
    """Open HTTP clients on router apps and close them after the test."""
    async with contextlib.AsyncExitStack() as stack:

        async def connect(app: FastAPI | None = None) -> httpx.AsyncClient:
            app = app or build()
            stack.push_async_callback(app.state.router.engines.aclose)
            stack.callback(app.state.router.journal.close)
            transport = httpx.ASGITransport(app=app)
            return await stack.enter_async_context(
                httpx.AsyncClient(transport=transport, base_url="http://router")
            )

        yield connect
    await engines.aclose()


@pytest.fixture
def app(build: Callable[..., FastAPI]) -> FastAPI:
    """Default router app."""
    return build()


@pytest.fixture
def router(app: FastAPI) -> Any:
    """Router of the default app."""
    return app.state.router


@pytest.fixture
async def client(connect: Callable[..., Any], app: FastAPI) -> httpx.AsyncClient:
    """HTTP client on the default app."""
    return await connect(app)


@pytest.fixture
def journal(tmp_path: Path) -> Callable[[], list[dict[str, Any]]]:
    """Read the request rows of the journal."""

    def read() -> list[dict[str, Any]]:
        path = tmp_path / "journal.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row for row in rows if "rid" in row]

    return read
