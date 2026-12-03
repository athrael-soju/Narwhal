"""Fixtures for the backend tests: runtime records, engine clients and launch directories."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest

RUNTIMES: dict[str, dict[str, Any]] = {
    "vllm": {
        "expected_packages": {"vllm": "0.30.0", "nixl": "0.7.0"},
        "model_dtype": "bfloat16",
        "kv_cache_dtype": "auto",
        "block_size": 128,
    },
    "sglang": {
        "backend": "sglang",
        "connector": "mooncake",
        "expected_packages": {"sglang": "0.5.23", "mooncake-transfer-engine": "0.3.6"},
        "model_dtype": "bfloat16",
        "kv_cache_dtype": "auto",
        "decode_cuda_graph_memory_gb": 2.0,
    },
    "trtllm": {
        "backend": "trtllm",
        "connector": "ucx",
        "expected_packages": {"tensorrt_llm": "1.4.0"},
        "model_dtype": "bfloat16",
        "kv_cache_dtype": "auto",
        "context_length": 4096,
    },
}


@pytest.fixture
def runtime() -> Callable[..., dict[str, Any]]:
    """Factory of runtime records of a backend with fields replaced."""
    return lambda backend, **fields: {**copy.deepcopy(RUNTIMES[backend]), **fields}


@pytest.fixture
def setting() -> Callable[[Mapping[str, str]], Callable[[str, str], str]]:
    """Factory of launch setting readers over a mapping."""
    return lambda values: lambda name, default: values.get(name, default)


@pytest.fixture
def engine_client() -> Callable[..., httpx.AsyncClient]:
    """Factory of HTTP clients that answer engine paths from a table."""

    def build(routes: Mapping[str, Any], seen: list | None = None, **options: Any):
        def handle(request: httpx.Request) -> httpx.Response:
            if seen is not None:
                seen.append(request)
            answer = routes[request.url.path]
            if isinstance(answer, httpx.Response):
                return answer
            if isinstance(answer, str):
                return httpx.Response(200, text=answer)
            return httpx.Response(200, json=answer)

        return httpx.AsyncClient(transport=httpx.MockTransport(handle), **options)

    return build


class FakeCalls:
    """Fake engine calls that record each request."""

    def __init__(self, props: dict[str, Any]) -> None:
        self.props = props
        self.gets: list[tuple[str, str]] = []
        self.posts: list[tuple[str, str, dict[str, Any]]] = []
        self.failure: Exception | None = None

    async def get(self, url: str, path: str, *, timeout_s: float) -> dict[str, Any]:
        """Record the request and return the engine properties."""
        self.gets.append((url, path))
        return self.props

    async def post(
        self, url: str, path: str, body: dict[str, Any], *, timeout_s: float
    ) -> dict[str, Any]:
        """Record the request and return a saved slot, or raise the set failure."""
        self.posts.append((url, path, body))
        if self.failure is not None:
            raise self.failure
        return {"n_saved": 42}


@pytest.fixture
def engine_calls() -> FakeCalls:
    """Fake calls to an engine with two slots."""
    return FakeCalls({"total_slots": 2})


@pytest.fixture
def launch_dir(tmp_path: Path) -> Callable[..., tuple[Path, dict[str, Any]]]:
    """Factory of run directories with a launch plan and its checked record."""

    def write(plan: dict[str, Any], **checked: Any) -> tuple[Path, dict[str, Any]]:
        run = tmp_path / "run"
        run.mkdir(exist_ok=True)
        data = json.dumps(plan).encode()
        (run / "launch.json").write_bytes(data)
        record = {"plan_sha256": hashlib.sha256(data).hexdigest(), **checked}
        (run / "checked.json").write_text(json.dumps(record))
        return run, plan

    return write


@pytest.fixture
def distribution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], Path]:
    """Function that installs the metadata of a package on the import path."""
    site = tmp_path / "site"
    site.mkdir()
    monkeypatch.syspath_prepend(str(site))

    def install(name: str, version: str) -> Path:
        info = site / f"{name.replace('-', '_')}-{version}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
        return site

    return install
