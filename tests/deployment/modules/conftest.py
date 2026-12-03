"""Checkpoint trees, a local host and HTTP fakes for the module tests."""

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
    """Make `os.sync` return at once."""
    # A sync flushes every file system of the shared machine and can take over 1 s.
    monkeypatch.setattr(os, "sync", lambda: None)


@pytest.fixture(autouse=True)
def one_trusted_certificate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Trust one CA certificate in each TLS context built by the code."""
    # Loading the whole CA bundle takes most of a second on a loaded machine.
    bundle = Path(certifi.where()).read_text()
    end = "-----END CERTIFICATE-----\n"
    (tmp_path / "ca.pem").write_text(bundle[: bundle.index(end) + len(end)])
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))


@pytest.fixture
def make_tree(tmp_path: Path) -> Callable[..., Path]:
    """Write checkpoint trees under `tmp_path`."""

    def make(name: str = "tree", files: dict[str, bytes] | None = None) -> Path:
        root = tmp_path / name
        for relative, data in (FILES if files is None else files).items():
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_bytes(data)
        return root

    return make


@pytest.fixture
def tree_digest(make_tree: Callable[..., Path]) -> Callable[[dict[str, bytes]], str]:
    """Compute the tree digest of a set of files."""
    names = iter(range(1000))

    def compute(files: dict[str, bytes] = FILES) -> str:
        return checkpoint.inspect_checkpoint(make_tree(f"reference-{next(names)}", files))[
            "model_tree_sha256"
        ]

    return compute


class LocalHost:
    """Run each host script with the local `sh`, raising on a non-zero exit."""

    def __init__(self, logs: Path) -> None:
        self.logs = logs
        self.scripts: list[str] = []

    def log(self, host: Any) -> Path:
        return self.logs / f"{host.id}.log"

    def run(self, host, stage, operation, script, *, payload=None, reason=None, feed=None) -> str:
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
    """Local host with its logs under `tmp_path`."""
    return LocalHost(tmp_path / "logs")


@dataclass
class Answer:
    """Hold the status, body and headers of one HTTP answer."""

    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


Route = Answer | Callable[[str, dict[str, str]], Answer]


class Web:
    """Answer each request from the route for its URL, with or without the query."""

    def __init__(self) -> None:
        self.routes: dict[str, Route] = {}
        self.requests: list[tuple[str, dict[str, str]]] = []

    def add(self, url: str, answer: Route | bytes | dict | list) -> None:
        if isinstance(answer, bytes):
            answer = Answer(body=answer)
        elif isinstance(answer, dict | list):
            answer = Answer(body=json.dumps(answer).encode())
        self.routes[url] = answer

    def answer(self, url: str, headers: dict[str, str]) -> Answer:
        self.requests.append((url, headers))
        route = self.routes.get(url) or self.routes.get(url.partition("?")[0])
        if route is None:
            raise ConnectionRefusedError(f"nothing answers {url}")
        return route(url, headers) if callable(route) else route


class _Response(io.BytesIO):
    """Serve one canned answer as an `http.client` response."""

    def __init__(self, answer: Answer) -> None:
        super().__init__(answer.body)
        self.status = answer.status
        self.reason = http.client.responses.get(answer.status, "")
        self._headers = answer.headers

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return self._headers.get(name, default)


class _Connection:
    """Send each `http.client` request to the Web."""

    web: Web
    scheme: str
    _get_content_length = staticmethod(http.client.HTTPConnection._get_content_length)

    def __init__(self, netloc: str, *_: Any, **__: Any) -> None:
        self.base = f"{self.scheme}://{netloc}"

    def request(self, method: str, path: str, headers: dict[str, str]) -> None:
        self.pending = (self.base + path, dict(headers))

    def getresponse(self) -> _Response:
        return _Response(self.web.answer(*self.pending))

    def close(self) -> None:
        pass


class _Handler(urllib.request.HTTPHandler):
    """Send each `urllib` request to the Web."""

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
    """Fake web for `http.client` connections and `urllib` requests."""
    found = Web()
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(_Handler(found)))
    for scheme, name in (("https", "HTTPSConnection"), ("http", "HTTPConnection")):
        connection = type(name, (_Connection,), {"web": found, "scheme": scheme})
        monkeypatch.setattr(http.client, name, connection)
    return found
