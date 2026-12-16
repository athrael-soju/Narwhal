"""Fixtures for the tool tests: fake web, tool arguments and file trees."""

from __future__ import annotations

import email.message
import io
import sys
import urllib.request
import urllib.response
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pytest


class Web:
    """Fake web that answers urllib requests from registered routes."""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, bytes]] = {}
        self.requested: list[str] = []

    def serve(self, url: str, body: bytes, status: int = 200) -> None:
        """Register the response to a URL."""
        self.routes[url] = (status, body)

    def handler(self) -> urllib.request.BaseHandler:
        """Handler that answers each urllib request from the routes and records its URL."""
        web = self

        class Handler(urllib.request.BaseHandler):
            def default_open(self, request: urllib.request.Request) -> urllib.response.addinfourl:
                url = request.full_url
                web.requested.append(url)
                status, body = web.routes.get(url, (404, b""))
                response = urllib.response.addinfourl(
                    io.BytesIO(body), email.message.Message(), url, status
                )
                response.msg = "fixture"
                return response

        return Handler()


@pytest.fixture
def web() -> Iterator[Web]:
    """Fake web installed as the urllib opener."""
    found = Web()
    urllib.request.install_opener(urllib.request.build_opener(found.handler()))
    yield found
    urllib.request.install_opener(None)


@pytest.fixture
def argv(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Function that sets the command-line arguments of the tool under test."""

    def set_argv(*arguments: str) -> None:
        monkeypatch.setattr(sys, "argv", ["tool", *arguments])

    return set_argv


@pytest.fixture
def tree(tmp_path: Path) -> Callable[[Mapping[str, str | bytes]], Path]:
    """Function that writes files under the test directory and returns the directory."""

    def write(files: Mapping[str, str | bytes]) -> Path:
        for name, content in files.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content)
        return tmp_path

    return write


@pytest.fixture
def benchmark_identity() -> dict[str, object]:
    """Identity block of a benchmark plan's evidence, for one engine on one GPU."""
    return {
        "narwhal_revision": "r",
        "model_id": "m",
        "benchmark_client_version": "c",
        "engine_image": "image",
        "engine_version": "v",
        "checkpoint_revision": "k",
        "gpu_shape": "8x B200",
        "gpu_allocation": {"n1": ["0"]},
        "initial_role_split": "1P1D",
    }
