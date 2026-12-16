"""Fixtures for the runtime tests: clocks, routers, engine contracts and builds, and a witness."""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from narwhal.config import SLO, EngineContract, EngineSpec, FleetConfig
from narwhal.observability.journal import RunJournal
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.runtime.lifecycle.builds import accept_build
from narwhal.runtime.witness import Gate, StateFile, Witness, respond
from narwhal.serving.router.routing import NarwhalRouter
from narwhal.types import Role

from ..conftest import CONTRACT

# 64 hex digits, the shortest hex control token.
TOKEN = "ab" * 32
DECODE_FIT = {
    "decode_min_requests": 1,
    "decode_max_requests": 64,
    "decode_min_kv_tokens": 1,
    "decode_max_kv_tokens": 65536,
    "decode_fit_mape": 0.05,
    "decode_cv_mape": 0.05,
}
ENGINES = (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))


class Clock:
    """Fake clock, advanced by hand."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        """Current time."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Move the clock forward."""
        self.now += seconds


@pytest.fixture
def clock() -> Clock:
    """Fake monotonic clock at t=1000 s."""
    return Clock()


@pytest.fixture
def wall() -> Clock:
    """Fake wall clock at Unix time 1 700 000 000."""
    return Clock(1_700_000_000.0)


@pytest.fixture
def token() -> str:
    """Valid router control token."""
    return TOKEN


@pytest.fixture
def write_profiles(tmp_path) -> Callable[[list[str]], None]:
    """Write a nominal profile for each named engine to the profile store."""

    def write(engines: list[str]) -> None:
        store = ProfileStore(tmp_path / "profiles.json", load=False)
        for iid in engines:
            store.put(Profile(iid, 1e-7, 1e-4, 0.02, 1e-4, 0.01, nominal=True, **DECODE_FIT))

    return write


@pytest.fixture
def make_config(tmp_path) -> Callable[..., FleetConfig]:
    """Make a fleet configuration of one prefill and two decode engines."""

    def make(**overrides) -> FleetConfig:
        engines = overrides.pop("engines", None) or [
            EngineSpec(iid, f"http://{iid}:8000", role=role) for iid, role in ENGINES
        ]
        settings = {
            "engines": engines,
            "profiles_path": tmp_path / "profiles.json",
            "state_path": tmp_path / "state" / "handoff.json",
            **overrides,
        }
        return FleetConfig(model="m", slo=SLO(ttft_s=2.0, tpot_s=0.1), **settings)

    return make


@pytest.fixture
def make_router(make_config, tmp_path) -> Callable[..., NarwhalRouter]:
    """Make a router of the three-engine fleet."""

    def make(
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        **overrides,
    ) -> NarwhalRouter:
        cfg = make_config(**overrides)
        return NarwhalRouter(cfg, RunJournal(tmp_path / "journal.jsonl"), transport, clock=clock)

    return make


@pytest.fixture
def router(make_router) -> NarwhalRouter:
    """Router of the three-engine fleet."""
    return make_router()


@pytest.fixture
def contract() -> EngineContract:
    """Complete engine contract."""
    return CONTRACT


@pytest.fixture
def upgrade(contract) -> EngineContract:
    """Next build of the complete engine contract, with a newer engine version."""
    return dataclasses.replace(contract, engine_version="0.2")


@pytest.fixture
def bind_members(upgrade) -> Callable[..., None]:
    """Function that binds every member to a next build and records that each runs it."""

    def bind(router: NarwhalRouter, build: EngineContract = upgrade) -> None:
        accept_build(router, build, list(router.membership.ids))
        for iid in router.membership.ids:
            router.builds.record(iid, build)

    return bind


@pytest.fixture
def replacement(make_router) -> NarwhalRouter:
    """Second router of the same fleet, to take a handoff."""
    return make_router()


@pytest.fixture
def wave_router(make_router) -> NarwhalRouter:
    """Router under the whole-wave restart policy."""
    return make_router(engine_restart_policy="whole_wave")


@pytest.fixture
def contract_router(make_router, contract) -> NarwhalRouter:
    """Router with an engine contract and a minimum of two decode engines."""
    return make_router(engine_contract=contract, min_decode=2)


@pytest.fixture
def lease_path(tmp_path) -> Path:
    """Path of the lease file in the test directory."""
    return tmp_path / "router.lease"


@pytest.fixture
def witness_state(tmp_path) -> StateFile:
    """Witness state file in the test directory, not yet written."""
    return StateFile(tmp_path / "witness" / "lease.json")


@pytest.fixture
def make_witness(witness_state, clock, wall) -> Callable[..., Witness]:
    """Make a witness on the fake clocks."""

    def make(state: StateFile = witness_state, **options) -> Witness:
        return Witness(state, clock=clock, wall_clock=wall, **options)

    return make


@pytest.fixture
def witness(make_witness, witness_state) -> Witness:
    """Witness that starts from a stored free lease at epoch 4."""
    witness_state.path.parent.mkdir()
    witness_state.save({"epoch": 4, "holder": "", "ttl_s": 0.0, "released": True})
    return make_witness()


@pytest.fixture
def witness_transport() -> Callable[[Witness, Gate], httpx.MockTransport]:
    """Make an HTTP transport that answers from a witness through its gate."""

    def make(witness: Witness, gate: Gate) -> httpx.MockTransport:
        def answer(request: httpx.Request) -> httpx.Response:
            status, payload, signature = respond(
                witness, gate, request.method, request.url.path, request.headers, request.content
            )
            return httpx.Response(status, content=payload, headers=signature)

        return httpx.MockTransport(answer)

    return make
