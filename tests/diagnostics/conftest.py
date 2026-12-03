"""Build the fleets, profiles, engine routes and clock for the diagnostics tests."""

from __future__ import annotations

import copy
import importlib
import json
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest

from narwhal.config import FleetConfig
from narwhal.engines.client import EngineClient, client_options
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.provenance import source_digest

Document = dict[str, Any]
Answer = object | Callable[[httpx.Request], object]


@pytest.fixture
def closed_url() -> str:
    """Local URL on a closed port."""
    return "http://127.0.0.1:1"


@pytest.fixture(scope="session", autouse=True)
def _warm_caches() -> None:
    """Load the package digest, command modules and HTTP stack before the timed tests."""
    source_digest()
    for module in ("config.cli", "deployment.cli", "dev.cli", "fleet.cli"):
        importlib.import_module(f"narwhal.{module}")
    for module in ("httpcore", "h11", "certifi", "anyio._backends._asyncio"):
        importlib.import_module(module)


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove the tool metrics address and proxy settings from the environment."""
    for name in ("NARWHAL_TOOL_METRICS_URL", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def fleet(tmp_path: Path) -> Document:
    """Two-engine fleet document with its profile store in `tmp_path`."""
    return {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": "test-model",
        "engines": [
            {"iid": "p0", "url": "http://p0:8000", "role": "prefill"},
            {"iid": "d0", "url": "http://d0:8000", "role": "decode"},
        ],
        "slo": {"ttft_s": 2.0, "tpot_s": 0.1},
        "profiles": {"path": str(tmp_path / "profiles.json")},
    }


@pytest.fixture
def contract() -> Document:
    """Smallest engine contract a fleet accepts."""
    return {"engine_version": "1.0.0", "connector": "NixlConnector"}


def changed(document: Document, settings: Mapping[str, object]) -> Document:
    """Copy `document` and set each dotted key of `settings`."""
    document = copy.deepcopy(document)
    for dotted, value in settings.items():
        *parents, key = dotted.split(".")
        node: Any = document
        for part in parents:
            node = node[int(part)] if isinstance(node, list) else node.setdefault(part, {})
        if isinstance(node, list) and int(key) == len(node):
            node.append(value)
        else:
            node[int(key) if isinstance(node, list) else key] = value
    return document


@pytest.fixture
def change() -> Callable[[Document, Mapping[str, object]], Document]:
    """Copy a document and set dotted keys such as `engines.0.url`."""
    return changed


@pytest.fixture
def write_fleet(tmp_path: Path) -> Callable[..., Path]:
    """Write a fleet file with dotted keys set."""

    def write(document: Document, settings: Mapping[str, object] = {}) -> Path:
        path = tmp_path / "fleet.json"
        path.write_text(json.dumps(changed(document, settings)))
        return path

    return write


@pytest.fixture
def load_fleet(write_fleet: Callable[..., Path]) -> Callable[..., FleetConfig]:
    """Write a fleet file with dotted keys set and load it."""
    return lambda document, settings={}: FleetConfig.load(write_fleet(document, settings))


def measured(iid: str, **fields: Any) -> Profile:
    """Build a measured profile for one engine."""
    values = {"ttft_a": 0.0, "ttft_b": 1e-4, "ttft_c": 0.01, "tpot_slope": 1e-6}
    values |= {"tpot_intercept": 0.01, "decode_min_requests": 1, "decode_max_requests": 8}
    values |= {"decode_min_kv_tokens": 100, "decode_max_kv_tokens": 10000}
    values |= {"decode_fit_mape": 0.01, "decode_cv_mape": 0.02}
    return Profile(iid=iid, **(values | fields))


@pytest.fixture
def profile() -> Callable[..., Profile]:
    """Build measured profiles within the default validation limits."""
    return measured


@pytest.fixture
def save_profiles() -> Callable[..., ProfileStore]:
    """Write profiles to the store of a fleet and reload the store."""

    def save(cfg: FleetConfig, *profiles: Profile) -> ProfileStore:
        store = ProfileStore(cfg.profiles_path)
        for profile in profiles:
            store.put(profile)
        return ProfileStore(cfg.profiles_path)

    return save


def respond(answer: Answer, request: httpx.Request) -> httpx.Response:
    """Answer one route with a status, a text, a JSON body or an error."""
    if callable(answer):
        answer = answer(request)
    if isinstance(answer, Exception):
        raise answer
    if isinstance(answer, int):
        return httpx.Response(answer)
    if isinstance(answer, str):
        return httpx.Response(200, text=answer)
    return httpx.Response(200, json=answer)


@pytest.fixture
def transport() -> Callable[[Mapping[str, Answer]], httpx.MockTransport]:
    """Serve fake engine routes keyed by host and path."""

    def build(routes: Mapping[str, Answer]) -> httpx.MockTransport:
        return httpx.MockTransport(
            lambda request: respond(
                routes.get(f"{request.url.host}{request.url.path}", 404), request
            )
        )

    return build


@pytest.fixture
def engine_routes() -> Callable[[str], dict[str, Answer]]:
    """Build the identity routes of a vLLM engine at version 1.0.0."""
    return lambda host: {
        f"{host}/version": {"version": "1.0.0"},
        f"{host}/metrics": "process_start_time_seconds 100\n",
    }


@pytest.fixture
async def engine_client(load_fleet, fleet, transport):
    """Engine client for `fleet`, with `p0` healthy and `d0` unhealthy."""
    cfg = load_fleet(fleet)
    health = transport({"p0/health": 200, "d0/health": 503})
    client = EngineClient(**client_options(cfg), transport=health)
    yield client
    await client.aclose()


class Clock:
    """Fake monotonic clock that a test moves forward."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.step = 0.0

    def __call__(self) -> float:
        self.now += self.step
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Replace `time.monotonic` with a fake clock for the test."""
    fake = Clock()
    monkeypatch.setattr(time, "monotonic", fake)
    return fake
