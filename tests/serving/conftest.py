"""Fixtures for the serving tests: fake engines, a fake lease, engine builds, apps and clients."""

from __future__ import annotations

import asyncio
import contextlib
import errno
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
from narwhal.observability.journal import RunJournal
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.serving import execution
from narwhal.serving.app import create_app
from narwhal.serving.policy import ServingPolicy
from narwhal.types import Role

from ..conftest import CONTRACT

MODEL = "test-model"
TOKEN = "ab" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}
DESCRIPTOR = {"remote_engine_id": "p0-engine", "remote_block_ids": [0, 1]}
PREFILLED = {"choices": [{"index": 0, "text": "", "kv_transfer_params": DESCRIPTOR}]}
HANG = "hang"

Reply = tuple[int, Any] | asyncio.Event | str | None


def chunk(text: str, token_id: int, *, chat: bool = False, **fields: Any) -> dict[str, Any]:
    """Completion chunk that carries one token."""
    choice: dict[str, Any] = {"index": 0, "token_ids": [token_id], **fields}
    choice["delta" if chat else "text"] = {"content": text} if chat else text
    return {"id": "cmpl-1", "choices": [choice]}


def sse(*events: Any, done: bool = True) -> bytes:
    """SSE body of the events, ended with [DONE] unless told otherwise."""
    lines = [f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events]
    return "".join([*lines, "data: [DONE]\n\n" if done else ""]).encode()


def decoded(*texts: str, chat: bool = False) -> tuple[int, bytes]:
    """HTTP 200 decode reply that streams one token for each text."""
    return 200, sse(*(chunk(t, i, chat=chat) for i, t in enumerate(texts)))


TRTLLM = {"backend": "trtllm", "connector": "ucx"}
ONE_TOKEN = {
    "choices": [],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


def one_token(chat: bool = False) -> bytes:
    """SSE body with one token and its usage."""
    return sse(chunk("A", 5, chat=chat, finish_reason="length"), ONE_TOKEN)


def trtllm_predictive(make_config: Callable[..., FleetConfig]) -> FleetConfig:
    """Fleet configuration on TensorRT-LLM with predictive admission and one attempt."""
    return make_config(admission="predictive", serving=ServingPolicy(max_attempts=1), **TRTLLM)


class Engines:
    """Fake engines that record each request and answer from queued replies."""

    def __init__(self) -> None:
        self.queued: dict[str, list[Reply]] = {}
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.refused: set[str] = set()
        self.exhausted: set[str] = set()
        self.stalls = 0
        self._tasks: set[asyncio.Task[None]] = set()
        self._arrival = asyncio.Event()

    def queue(self, host: str, *replies: Reply) -> None:
        """Queue replies for a host, or for one path of a host."""
        self.queued.setdefault(host, []).extend(replies)

    def legs(self, host: str) -> list[dict[str, Any]]:
        """Request bodies received by a host."""
        return [body for seen, _, body in self.requests if seen == host]

    async def arrived(self, count: int) -> None:
        """Wait until the engines have received a number of requests."""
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
        """Answer a request sent over the HTTP transport."""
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
        """Socket connected to a fake engine, a refusal for a refused host, or no answer.

        A dial to an exhausted host fails as a router with no file descriptor left does.

        While `stalls` is above 0, the next connection never completes and takes one from it.
        """
        if host in self.refused:
            raise ConnectionRefusedError(f"{host} refused")
        if host in self.exhausted:
            raise OSError(errno.EMFILE, "Too many open files")
        if self.stalls > 0:
            self.stalls -= 1
            await asyncio.Event().wait()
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
                kept = bytes | str | asyncio.Event
                raw = [p if isinstance(p, kept) else json.dumps(p).encode() for p in parts]
                sent = [p for p in raw if p != HANG and not isinstance(p, asyncio.Event)]
                size = sum(len(p) for p in sent) + (HANG in raw)
                writer.write(f"HTTP/1.1 {status} X\r\ncontent-length: {size}\r\n\r\n".encode())
                for part in raw:
                    if isinstance(part, asyncio.Event):
                        await writer.drain()
                        await part.wait()
                        continue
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
        """Cancel the connections that the engines still serve."""
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


class FakeLease:
    """Lease whose validity is fixed at construction and that records its release."""

    def __init__(self, *, valid: bool) -> None:
        self.holder = "router-a"
        self.epoch = 4
        self.owned = valid
        self.released = False
        self._valid = valid

    def valid(self) -> bool:
        """Whether the lease was built valid and is not released."""
        return self._valid

    def serving_delay(self) -> float:
        """Zero seconds."""
        return 0.0

    def read(self) -> None:
        """No lease record."""
        return None

    def claim(self) -> bool:
        """Succeed when the lease is valid."""
        return self._valid

    def renew(self) -> bool:
        """Succeed when the lease is valid."""
        return self._valid

    def release(self) -> None:
        """Record the release and end the validity."""
        self.released = True
        self._valid = False


def hold(router: Any, state: str) -> None:
    """Put a router in a named state that holds it from serving."""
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
    """Nominal profile of an engine."""
    # Prefill takes 0.1 ms per prompt token plus 10 ms. A token interval is 10 ms plus 1 µs per
    # KV token.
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
    """Make a fleet configuration with profiles, by default one prefill and one decode engine."""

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
    """Router application built once before the tests of the session."""
    tmp = tmp_path_factory.mktemp("warm")
    cfg = FleetConfig(model=MODEL, engines=[EngineSpec("e0", "http://e0:8000")], slo=SLO(2.0, 0.1))
    create_app(cfg, journal_path=tmp / "journal.jsonl", control_token=TOKEN)


@pytest.fixture
def full_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Decode seat check that refuses every request for a slot wait."""
    refusal = execution.DecodeCheck("slot_wait", 1.0)
    monkeypatch.setattr(execution, "decode_check", lambda *_, **__: refusal)


@pytest.fixture
def two_builds() -> Callable[[Any, list[str]], None]:
    """Function that makes a router accept a next build for the engines that run it."""

    def accept(router: Any, upgraded: list[str]) -> None:
        router.builds.accept(CONTRACT, upgraded)
        for iid in upgraded:
            router.builds.record(iid, CONTRACT)
        router.sync_builds()

    return accept


@pytest.fixture
def engines() -> Engines:
    """Fake engines with no replies queued."""
    return Engines()


@pytest.fixture
def journals() -> list[RunJournal]:
    """Journals of the router applications a test builds."""
    return []


@pytest.fixture
def build(
    make_config: Callable[..., FleetConfig],
    engines: Engines,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    journals: list[RunJournal],
) -> Callable[..., FastAPI]:
    """Make a router application whose engine calls reach the fake engines."""
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))

    def build(config: FleetConfig | None = None, **options: Any) -> FastAPI:
        cfg = config or make_config()
        app = create_app(
            cfg, journal_path=tmp_path / "journal.jsonl", control_token=TOKEN, **options
        )
        router = app.state.router
        router.journal.open()
        journals.append(router.journal)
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
    """Make an HTTP client of a router application, closed after the test."""
    async with contextlib.AsyncExitStack() as stack:

        async def connect(app: FastAPI | None = None, *, token: bool = True) -> httpx.AsyncClient:
            app = app or build()
            stack.push_async_callback(app.state.router.engines.aclose)
            stack.callback(app.state.router.journal.close)
            transport = httpx.ASGITransport(app=app)
            return await stack.enter_async_context(
                httpx.AsyncClient(
                    transport=transport, base_url="http://router", headers=AUTH if token else None
                )
            )

        yield connect
    await engines.aclose()


@pytest.fixture
def app(build: Callable[..., FastAPI]) -> FastAPI:
    """Router application of the default fleet."""
    return build()


@pytest.fixture
def router(app: FastAPI) -> Any:
    """Router of the default application."""
    return app.state.router


@pytest.fixture
async def client(connect: Callable[..., Any], app: FastAPI) -> httpx.AsyncClient:
    """HTTP client of the default application that sends the control token."""
    return await connect(app)


@pytest.fixture
async def anonymous(connect: Callable[..., Any], app: FastAPI) -> httpx.AsyncClient:
    """HTTP client of the default application without the control token."""
    return await connect(app, token=False)


@pytest.fixture
def journal(tmp_path: Path, journals: list[RunJournal]) -> Callable[[], list[dict[str, Any]]]:
    """Reader of the request rows in the journal, once every queued row is written."""

    def read() -> list[dict[str, Any]]:
        for opened in journals:
            opened.flush()
        path = tmp_path / "journal.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row for row in rows if "rid" in row]

    return read
