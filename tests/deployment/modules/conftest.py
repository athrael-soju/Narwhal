"""Fixtures for the deployment module tests: checkpoint trees, a local host and a fake web."""

from __future__ import annotations

import email.message
import http.client
import io
import json
import os
import subprocess
import urllib.request
import urllib.response
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import certifi
import pytest

from narwhal.deployment.launch_engine import checkpoint

FILES = {"config.json": b'{"architectures": ["TestForCausalLM"]}', "weights/model.bin": b"w" * 64}


@pytest.fixture(autouse=True)
def instant_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """os.sync replaced by a no-op."""
    monkeypatch.setattr(os, "sync", lambda: None)


@pytest.fixture(autouse=True)
def one_trusted_certificate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CA bundle of one certificate, named by SSL_CERT_FILE."""
    bundle = Path(certifi.where()).read_text()
    end = "-----END CERTIFICATE-----\n"
    (tmp_path / "ca.pem").write_text(bundle[: bundle.index(end) + len(end)])
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))


@pytest.fixture
def make_tree(tmp_path: Path) -> Callable[..., Path]:
    """Builder of a checkpoint tree in the test directory."""

    def make(name: str = "tree", files: dict[str, bytes] | None = None) -> Path:
        root = tmp_path / name
        for relative, data in (FILES if files is None else files).items():
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_bytes(data)
        return root

    return make


@pytest.fixture
def tree_digest(make_tree: Callable[..., Path]) -> Callable[[dict[str, bytes]], str]:
    """Function that computes the tree digest of a set of files."""
    names = iter(range(1000))

    def compute(files: dict[str, bytes] = FILES) -> str:
        return checkpoint.inspect_checkpoint(make_tree(f"reference-{next(names)}", files))[
            "model_tree_sha256"
        ]

    return compute


class LocalHost:
    """Fake SSH that runs each script in a local shell."""

    def __init__(self, logs: Path) -> None:
        self.logs = logs
        self.scripts: list[str] = []

    def log(self, host: Any) -> Path:
        """Path of the log of a host."""
        return self.logs / f"{host.id}.log"

    def run(self, host, stage, operation, script, *, payload=None, reason=None, feed=None) -> str:
        """Run a script locally and return its output."""
        self.scripts.append(script)
        stdin = payload.read_bytes() if payload is not None else b""
        done = subprocess.run(["sh", "-c", script], input=stdin, capture_output=True, check=False)
        if done.returncode:
            lines = done.stderr.decode().splitlines()
            raise RuntimeError(
                f"{operation} exited {done.returncode}: {lines[-1] if lines else ''}"
            )
        return done.stdout.decode().strip()


@pytest.fixture
def local_host(tmp_path: Path) -> LocalHost:
    """Local host with its logs in the test directory."""
    return LocalHost(tmp_path / "logs")


@dataclass
class Answer:
    """HTTP answer of a fake route."""

    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


Route = Answer | Callable[[str, dict[str, str]], Answer]


class Web:
    """Fake web that answers each URL from its routes and records the requests."""

    def __init__(self) -> None:
        self.routes: dict[str, Route] = {}
        self.requests: list[tuple[str, dict[str, str]]] = []

    def add(self, url: str, answer: Route | bytes | dict | list) -> None:
        """Set the answer of a URL."""
        if isinstance(answer, bytes):
            answer = Answer(body=answer)
        elif isinstance(answer, dict | list):
            answer = Answer(body=json.dumps(answer).encode())
        self.routes[url] = answer

    def answer(self, url: str, headers: dict[str, str]) -> Answer:
        """Record a request and return the answer of its route."""
        self.requests.append((url, headers))
        route = self.routes.get(url) or self.routes.get(url.partition("?")[0])
        if route is None:
            raise ConnectionRefusedError(f"nothing answers {url}")
        return route(url, headers) if callable(route) else route


class _Response(io.BytesIO):
    def __init__(self, answer: Answer) -> None:
        super().__init__(answer.body)
        self.status = answer.status
        self.reason = http.client.responses.get(answer.status, "")
        self._headers = answer.headers

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return self._headers.get(name, default)


class _Connection:
    web: Web
    scheme: str
    _get_content_length = staticmethod(http.client.HTTPConnection._get_content_length)

    default_port = 443

    def __init__(self, netloc: str, *_: Any, **__: Any) -> None:
        self.base = f"{self.scheme}://{netloc}"

    def request(self, method: str, path: str, headers: dict[str, str]) -> None:
        self.pending = (self.base + path, dict(headers))

    def getresponse(self) -> _Response:
        return _Response(self.web.answer(*self.pending))

    def close(self) -> None:
        pass


class _Handler(urllib.request.HTTPHandler):
    def __init__(self, web: Web) -> None:
        super().__init__()
        self.web = web

    def http_open(self, request: urllib.request.Request) -> urllib.response.addinfourl:
        found = self.web.answer(request.full_url, dict(request.header_items()))
        headers = email.message.Message()
        for name, value in found.headers.items():
            headers[name] = value
        response = urllib.response.addinfourl(
            io.BytesIO(found.body), headers, request.full_url, found.status
        )
        response.msg = http.client.responses.get(found.status, "")
        return response


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Web:
    """Fake web behind urllib and http.client."""
    found = Web()
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(_Handler(found)))
    for scheme, name in (("https", "HTTPSConnection"), ("http", "HTTPConnection")):
        connection = type(name, (_Connection,), {"web": found, "scheme": scheme})
        monkeypatch.setattr(http.client, name, connection)
    return found
