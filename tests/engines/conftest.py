"""Fixtures for the engine tests: fake engine, clients, HTTP replies and attestation records."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import zmq

from narwhal.backends.vllm.connector import NixlConnector
from narwhal.backends.vllm.dialect import VllmDialect
from narwhal.config import SLO, EngineContract, EngineSpec, FleetConfig
from narwhal.engines import host_process
from narwhal.engines.attestation import AttestationDocument, EngineIdentity
from narwhal.engines.client import EngineClient

DIGEST = "sha256:" + "a" * 64
VERSION = "1.2.3"
STARTED = 1_700_000_000.5


def http(
    status: int = 200,
    body: bytes | str | dict | list = b"",
    *,
    chunks: list[bytes] | None = None,
    end: bool = True,
    close: bool = True,
) -> bytes:
    """Raw HTTP/1.1 response with a plain or chunked body."""
    head = [f"HTTP/1.1 {status} X", f"connection: {'close' if close else 'keep-alive'}"]
    if chunks is not None:
        head.append("transfer-encoding: chunked")
        payload = b"".join(b"%x\r\n%s\r\n" % (len(chunk), chunk) for chunk in chunks)
        payload += b"0\r\n\r\n" if end else b""
    else:
        payload = json.dumps(body).encode() if isinstance(body, dict | list) else body
        payload = payload.encode() if isinstance(payload, str) else payload
        head.append(f"content-length: {len(payload)}")
    return ("\r\n".join(head) + "\r\n\r\n").encode() + payload


def sse(*frames: dict | str) -> bytes:
    """SSE body with one data line for each frame."""
    return b"".join(
        f"data: {frame if isinstance(frame, str) else json.dumps(frame)}\n\n".encode()
        for frame in frames
    )


def token(text: str = "x", ids: list[int] | None = None) -> dict:
    """Completion frame that carries one token."""
    return {"choices": [{"index": 0, "text": text, "token_ids": [7] if ids is None else ids}]}


@dataclass
class Sent:
    """Request received by the fake engine."""

    line: str
    headers: dict[str, str]
    body: Any


class Engine:
    """Fake engine that answers requests on socket pairs with scripted replies."""

    def __init__(self) -> None:
        self.replies: list[tuple[bytes, bool, Callable[[Sent], bool] | None]] = []
        self.sent: list[Sent] = []
        self.peers: list[socket.socket] = []
        self._loop: asyncio.AbstractEventLoop | None = None

    def reply(
        self, raw: bytes, *, hang_up: bool = False, when: Callable[[Sent], bool] | None = None
    ) -> None:
        """Queue a raw reply, for the next request or for the first one that matches."""
        self.replies.append((raw, hang_up, when))

    async def dial(self, host: str, port: int) -> socket.socket:
        """Open a socket pair that the fake engine answers."""
        ours, peer = socket.socketpair()
        ours.setblocking(False)
        peer.setblocking(False)
        self.peers.append(peer)
        self._loop = asyncio.get_running_loop()
        self._loop.add_reader(peer, self._answer, peer, bytearray())
        return ours

    def _answer(self, peer: socket.socket, buffer: bytearray) -> None:
        try:
            data = peer.recv(1 << 20)
        except ConnectionResetError:
            # A client that closes before it reads the reply, such as after a deadline, resets it.
            data = b""
        if not data:
            asyncio.get_running_loop().remove_reader(peer)
            return
        buffer += data
        while (end := buffer.find(b"\r\n\r\n")) >= 0:
            line, *fields = buffer[:end].decode().split("\r\n")
            headers = dict(field.split(": ", 1) for field in fields)
            size = int(headers["content-length"])
            if len(buffer) < end + 4 + size:
                return
            self.sent.append(Sent(line, headers, json.loads(buffer[end + 4 : end + 4 + size])))
            del buffer[: end + 4 + size]
            sent = self.sent[-1]
            for reply in self.replies:
                raw, hang_up, when = reply
                if when is None or when(sent):
                    self.replies.remove(reply)
                    peer.sendall(raw)
                    if hang_up:
                        peer.shutdown(socket.SHUT_WR)
                    break

    def close(self) -> None:
        """Close every socket of the fake engine."""
        for peer in self.peers:
            if self._loop is not None and not self._loop.is_closed():
                self._loop.remove_reader(peer)
            peer.close()


@pytest.fixture(autouse=True)
def _feeds_stop() -> Any:
    """Fail a test that leaves a residency feed thread running."""
    yield
    running = [t.name for t in threading.enumerate() if t.name == "residency-feed"]
    assert running == [], "a residency feed thread outlived its test"


@pytest.fixture
def engine() -> Any:
    """Fake engine, closed after the test."""
    fake = Engine()
    yield fake
    fake.close()


@pytest.fixture
def make_client(engine: Engine) -> Callable[..., EngineClient]:
    """Factory of engine clients that dial the fake engine."""

    def make(**options: Any) -> EngineClient:
        settings: dict[str, Any] = {
            "kv": NixlConnector(),
            "dialect": VllmDialect(),
            "model": "m",
            "dial": engine.dial,
            "transport": routes({}),
        }
        return EngineClient(**(settings | options))

    return make


def routes(table: dict[str, Any]) -> httpx.MockTransport:
    """Mock transport that answers each path from a table."""

    def handle(request: httpx.Request) -> httpx.Response:
        found = table.get(request.url.path)
        if callable(found):
            return found(request)
        if found is None:
            return httpx.Response(404)
        if isinstance(found, httpx.Response):
            return found
        if isinstance(found, str):
            return httpx.Response(200, text=found)
        return httpx.Response(200, json=found)

    return httpx.MockTransport(handle)


def vllm_routes(version: str = VERSION, started: float = STARTED, **extra: Any) -> dict:
    """Version and metrics routes of a vLLM engine."""
    return {
        "/version": {"version": version},
        "/metrics": f"process_start_time_seconds {started}\n",
        **extra,
    }


@pytest.fixture
def contract() -> EngineContract:
    """Engine contract with a version, an image digest and the NIXL connector."""
    return EngineContract(engine_version=VERSION, image_digest=DIGEST, connector="NixlConnector")


@pytest.fixture
def document(contract: EngineContract) -> AttestationDocument:
    """Attestation document with a source for each populated field and a launch record."""
    sources = {"engine_version": "image", "image_digest": "registry", "connector": "launch"}
    sources["enforce_handshake_compat"] = "launch"
    return AttestationDocument(contract, sources, {"args": ["--max-num-seqs", "8"]})


@pytest.fixture
def identity() -> EngineIdentity:
    """Identity of the running test engine."""
    return EngineIdentity(VERSION, STARTED)


@pytest.fixture
def fleet(contract: EngineContract, attestation_key: Path) -> FleetConfig:
    """Fleet of two engines with attestation sidecars, the test contract and attestation key."""
    engines = [
        EngineSpec("e0", "http://e0:8000", attestation_url="http://e0:8010/v1/attestation"),
        EngineSpec("e1", "http://e1:8000", attestation_url="http://e1:8010/v1/attestation"),
    ]
    return FleetConfig(
        model="m",
        engines=engines,
        slo=SLO(ttft_s=2.0, tpot_s=0.1),
        engine_contract=contract,
        attestation_key_path=attestation_key,
    )


@pytest.fixture
def records(tmp_path, monkeypatch):
    """Boot record directory in the test directory, with boot ID b1."""
    monkeypatch.setattr(host_process, "BOOT_RECORDS", tmp_path)
    monkeypatch.setattr(host_process, "BOOT_ID", tmp_path / "boot_id")
    (tmp_path / "boot_id").write_text("b1\n")
    directory = tmp_path / f"narwhal-{os.geteuid()}"
    directory.mkdir(mode=0o700)
    return directory


@pytest.fixture
def replay():
    """Replay socket and its endpoint."""
    context = zmq.Context()
    router = context.socket(zmq.ROUTER)
    router.setsockopt(zmq.LINGER, 0)
    port = router.bind_to_random_port("tcp://127.0.0.1")
    yield router, f"tcp://127.0.0.1:{port}"
    router.close()
    context.term()
