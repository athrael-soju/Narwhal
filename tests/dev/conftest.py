"""Build templates, run directories and a fake router for the dev tests."""

from __future__ import annotations

import copy
import hashlib
import importlib
import io
import itertools
import json
import platform
import random
import socket
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from narwhal import provenance
from narwhal.dev import target, watch

Document = dict[str, Any]
ENGINES = 2
# `llama-server --version` output of the pinned build 12365.
VERSION_LINE = "version: 12365 (12365, commit 0123abc)\nbuilt with cc (build 12365, commit 0123abc)"
# Process identity from an earlier boot.
DEAD = {"pid": 1, "boot_id": "an-earlier-boot", "start_ticks": 0}


def sha256(data: bytes) -> str:
    """Hex SHA-256 of `data`."""
    return hashlib.sha256(data).hexdigest()


def write_json(path: Path, document: object) -> Path:
    """Write `document` to `path` as JSON and return the path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))
    return path


@pytest.fixture(scope="session", autouse=True)
def preloaded() -> None:
    """Load the slow imports, the source digest and a first frame before the timed tests."""
    for name in ("config.cli", "deployment.cli", "diagnostics.bundle", "fleet.cli"):
        importlib.import_module(f"narwhal.{name}")
    provenance.source_digest()
    reading = ({"pools": {"prefill": ["n1"]}}, "")
    context = watch.Context(None, "", "m", 1)
    watch.follow("", context, frames=1, fetch=lambda url: reading, out=Terminal())
    httpx.Client().close()


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Move the Hugging Face cache into `tmp_path` and clear the dev command keys."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("NARWHAL_ENGINE_API_KEY", "NARWHAL_ROUTER_TOKEN"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def port_base() -> int:
    """Pick a router port with eight free ports above it."""
    for _ in range(50):
        base = random.randrange(20000, 60000)
        try:
            for port in range(base, base + 9):
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", port))
        except OSError:
            continue
        return base
    raise RuntimeError("no free range of loopback ports")


def engine_archive(files: dict[str, bytes]) -> bytes:
    """Pack `files` into an engine build archive."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755
            bundle.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


@pytest.fixture
def archive() -> bytes:
    """Engine build with a server binary and one library."""
    return engine_archive({"build/bin/llama-server": b"#!/bin/sh\n", "build/lib/libggml.so": b""})


@pytest.fixture
def model_bytes() -> bytes:
    """Content of the pinned test model."""
    return b"GGUF test model"


@pytest.fixture
def direct_template(archive: bytes, model_bytes: bytes, port_base: int) -> Document:
    """Build a llama.cpp template that pins the test engine build and model."""
    document = copy.deepcopy(target.installed()["direct-qwen35-08b-v1.json"])
    pinned = [{"name": "engine.tar.gz", "sha256": sha256(archive)}]
    document["model"].update(
        repository="test/model", revision="r1", filename="tiny.gguf", sha256=sha256(model_bytes)
    )
    document["engine"].update(
        url="https://downloads.invalid/{name}",
        builds={
            "none": {platform.machine(): pinned},
            "gpu": {"detect": ["/nonexistent/narwhal-test-device"], platform.machine(): pinned},
        },
    )
    document["allocation"]["engine_count"] = ENGINES
    document["ports"] = {"router": port_base, "engine_first": port_base + 1}
    return document


@pytest.fixture
def get(archive: bytes, model_bytes: bytes) -> Callable[[str, Path], None]:
    """Serve the pinned test files as downloads and record each URL."""
    urls: list[str] = []

    def get(url: str, path: Path) -> None:
        urls.append(url)
        path.write_bytes(archive if url.endswith(".tar.gz") else model_bytes)

    get.urls = urls  # type: ignore[attr-defined]
    return get


@pytest.fixture
def engine_binary(tmp_path: Path, fp: Any) -> Path:
    """Write a fake llama.cpp server that reports the pinned build."""
    binary = tmp_path / "bin" / "llama-server"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    fp.register([str(binary), "--version"], stdout=VERSION_LINE, occurrences=10)
    return binary


@pytest.fixture
def fleet_file(tmp_path: Path, direct_template: Document) -> Callable[..., Path]:
    """Write a local fleet file for a template, a spec and spec.local fields."""

    def write(
        root: Path, template: Document | None = None, spec: Document | None = None, **local: Any
    ) -> Path:
        text = json.dumps(direct_template if template is None else template)
        source = tmp_path / "templates" / f"{sha256(text.encode())[:12]}.json"
        source.parent.mkdir(exist_ok=True)
        source.write_text(text)
        document = {
            "apiVersion": "narwhal-inference.com/v1alpha1",
            "kind": "NarwhalFleet",
            "metadata": {"name": "fleet"},
            "spec": {"local": {"template": str(source), **local}, **(spec or {})},
        }
        return write_json(root / target.FLEET_FILE, document)

    return write


@pytest.fixture
def prepared(tmp_path, fleet_file, engine_binary, model_bytes, get):
    """Prepare the instance in `run` from a fleet file with the given fields."""
    model = tmp_path / "m.gguf"
    model.write_bytes(model_bytes)

    def prepare(spec=None, **local):
        root = tmp_path / "run"
        fields = {"model": str(model), "engineBinary": str(engine_binary), **local}
        fleet = target.load(fleet_file(root, spec=spec, **fields))
        return fleet, target.prepare(fleet, root, get)

    return prepare


@pytest.fixture
def launched(tmp_path: Path, direct_template: Document) -> Callable[..., Path]:
    """Write the run directory of a launched fleet in a lifecycle phase."""

    def write(
        phase: str | None = "ready",
        *,
        request: Document | None = None,
        processes: list[Document] | None = None,
        router_fleet: bool = True,
    ) -> Path:
        root = tmp_path / "run"
        run = root / "run-1"
        instance = {
            "schema": "narwhal.dev-instance",
            "schema_version": 1,
            "start": "direct",
            "router_url": f"http://127.0.0.1:{direct_template['ports']['router']}",
            "ports": direct_template["ports"],
            "engine_count": ENGINES,
            "python_executable": sys.executable,
        }
        write_json(root / "instance.json", instance)
        template = {**direct_template, "request": request or {}}
        write_json(root / "template.json", template)
        run.mkdir(parents=True, exist_ok=True)
        if router_fleet:
            write_json(run / "fleet.json", {"model": "test-model", "engines": []})
        if phase is not None:
            state = {"run": str(run), "phase": phase, "processes": processes or []}
            write_json(root / "lifecycle.json", state)
        return root

    return write


def stream(*chunks: Document) -> bytes:
    """Encode `chunks` as a server-sent event stream."""
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    return ("".join(lines) + "data: [DONE]\n\n").encode()


def token(text: str) -> Document:
    """Stream chunk with `text` as output."""
    return {"choices": [{"delta": {"content": text}}]}


@pytest.fixture
def router() -> Callable[..., httpx.MockTransport]:
    """Build a router transport that answers with `reply` and records each body."""

    def build(reply: Callable[[Document], httpx.Response]) -> httpx.MockTransport:
        bodies: list[Document] = []

        def handle(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            bodies.append(body)
            return reply(body)

        transport = httpx.MockTransport(handle)
        transport.bodies = bodies  # type: ignore[attr-defined]
        return transport

    return build


def clock(step: float = 10.0) -> Callable[[], float]:
    """Fake clock that advances `step` seconds per reading."""
    return itertools.count(step, step).__next__


def histogram(name: str, counts: dict[str, float]) -> str:
    """Build the Prometheus lines of histogram `name`."""
    return "".join(f'{name}_bucket{{le="{le}"}} {count}\n' for le, count in counts.items())


def metrics(
    served: float = 0, tokens: float = 0, ttft: dict[str, float] | None = None, **counters: float
) -> str:
    """Build router metrics with the given counters."""
    text = f"narwhal_served_total {served}\nnarwhal_output_tokens_total {tokens}\n"
    text += "".join(f"narwhal_{name}_total {value}\n" for name, value in counters.items())
    return text + histogram("narwhal_ttft_seconds", ttft or {"0.1": 0, "+Inf": 0})


@pytest.fixture
def state() -> Document:
    """Router state with one prefill and two decode engines."""
    return {
        "pools": {"prefill": ["n1"], "decode": ["n2", "n3"]},
        "resident": {"n1": {"a": 1}, "n2": {"b": 2, "c": 1}},
        "draining": ["n3"],
        "flips": [{"iid": "n2", "to": "decode"}],
    }


class Terminal(io.StringIO):
    """Collect the live view as a terminal does."""

    def isatty(self) -> bool:
        """Report a terminal."""
        return True
