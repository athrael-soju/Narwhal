"""Share clocks, routers and witnesses across the runtime tests."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from narwhal.config import SLO, EngineContract, EngineSpec, FleetConfig
from narwhal.observability.journal import RunJournal
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.runtime.witness import Gate, StateFile, Witness, respond
from narwhal.serving.router.routing import NarwhalRouter
from narwhal.types import Role

TOKEN = "ab" * 32
# A decode fit measured over 1 to 64 requests and 1 to 65536 KV tokens, within 5 % error.
DECODE_FIT = {
    "decode_min_requests": 1,
    "decode_max_requests": 64,
    "decode_min_kv_tokens": 1,
    "decode_max_kv_tokens": 65536,
    "decode_fit_mape": 0.05,
    "decode_cv_mape": 0.05,
}
CONTRACT = EngineContract(
    engine_version="0.1",
    image_digest="sha256:" + "a" * 64,
    transfer_version="1",
    connector_version=1,
    model_architecture="TestForCausalLM",
    model_dtype="bfloat16",
    kv_heads=8,
    head_size=128,
    hidden_layers=32,
    attention_backend="FLASH_ATTN",
    kv_cache_dtype="auto",
    cross_layers_blocks=False,
    hybrid_kv_cache_manager=False,
    connector="nixl",
    kv_role="kv_both",
    transfer_mode="push",
    speculative_config="none",
)
ENGINES = (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))


class Clock:
    """Hold a time that a test moves with `advance`."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> Clock:
    """Manual monotonic clock."""
    return Clock()


@pytest.fixture
def wall() -> Clock:
    """Manual wall clock, in Unix seconds."""
    return Clock(1_700_000_000.0)


@pytest.fixture
def token() -> str:
    """Control token for the tests."""
    return TOKEN


@pytest.fixture
def write_profiles(tmp_path) -> Callable[[list[str]], None]:
    """Write profiles for the given engines."""

    def write(engines: list[str]) -> None:
        store = ProfileStore(tmp_path / "profiles.json", load=False)
        for iid in engines:
            store.put(Profile(iid, 1e-7, 1e-4, 0.02, 1e-4, 0.01, nominal=True, **DECODE_FIT))

    return write


@pytest.fixture
def make_config(tmp_path) -> Callable[..., FleetConfig]:
    """Build a fleet config of one prefill and two decode engines."""

    def make(**overrides) -> FleetConfig:
        engines = [EngineSpec(iid, f"http://{iid}:8000", role=role) for iid, role in ENGINES]
        settings = {
            "profiles_path": tmp_path / "profiles.json",
            "state_path": tmp_path / "state" / "handoff.json",
            **overrides,
        }
        return FleetConfig(model="m", engines=engines, slo=SLO(ttft_s=2.0, tpot_s=0.1), **settings)

    return make


@pytest.fixture
def make_router(make_config, tmp_path) -> Callable[..., NarwhalRouter]:
    """Build routers over the test fleet."""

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
    """Build a router in control of the test fleet."""
    return make_router()


@pytest.fixture
def contract() -> EngineContract:
    """Engine contract with every attested field set."""
    return CONTRACT


@pytest.fixture
def replacement(make_router) -> NarwhalRouter:
    """Build a second router that receives a handoff."""
    return make_router()


@pytest.fixture
def wave_router(make_router) -> NarwhalRouter:
    """Build a router under the whole-wave restart policy."""
    return make_router(engine_restart_policy="whole_wave")


@pytest.fixture
def contract_router(make_router, contract) -> NarwhalRouter:
    """Build a router with an engine contract and a two-decode floor."""
    return make_router(engine_contract=contract, min_decode=2)


@pytest.fixture
def lease_path(tmp_path) -> Path:
    """Shared lease file in `tmp_path`."""
    return tmp_path / "router.lease"


@pytest.fixture
def witness_state(tmp_path) -> StateFile:
    """Witness state file in `tmp_path`."""
    return StateFile(tmp_path / "witness" / "lease.json")


@pytest.fixture
def make_witness(witness_state, clock, wall) -> Callable[..., Witness]:
    """Build witnesses on the manual clocks."""

    def make(state: StateFile = witness_state, **options) -> Witness:
        return Witness(state, clock=clock, wall_clock=wall, **options)

    return make


@pytest.fixture
def witness(make_witness, witness_state) -> Witness:
    """Build a witness with a free lease at epoch 4."""
    witness_state.path.parent.mkdir()
    witness_state.save({"epoch": 4, "holder": "", "ttl_s": 0.0, "released": True})
    return make_witness()


@pytest.fixture
def witness_transport() -> Callable[[Witness, Gate], httpx.MockTransport]:
    """Serve a witness's lease routes in process."""

    def make(witness: Witness, gate: Gate) -> httpx.MockTransport:
        def answer(request: httpx.Request) -> httpx.Response:
            status, payload, signature = respond(
                witness, gate, request.method, request.url.path, request.headers, request.content
            )
            return httpx.Response(status, content=payload, headers=signature)

        return httpx.MockTransport(answer)

    return make
