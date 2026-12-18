"""Fixtures for the runtime tests: clocks, routers, attested engines, builds and a witness."""

from __future__ import annotations

import dataclasses
import json
import time
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from narwhal.config import SLO, EngineContract, EngineSpec, FleetConfig
from narwhal.engines.attestation import AttestationDocument, EngineIdentity, make_attestation
from narwhal.engines.attestation import sign_attestation as sign
from narwhal.engines.client import EngineError
from narwhal.engines.stream import parse_event
from narwhal.observability.journal import RunJournal
from narwhal.profiling.generation import binding_digest
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.runtime.lifecycle import readmission
from narwhal.runtime.lifecycle.builds import accept_build
from narwhal.runtime.witness import Gate, StateFile, Witness, respond
from narwhal.serving.router.routing import NarwhalRouter
from narwhal.types import Role

from ..conftest import ATTESTATION_KEY, CONTRACT, fleet_calibration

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
STARTED = 1_700_000_000.5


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


def sidecar_url(iid: str) -> str:
    """Attestation URL of an engine of the test fleet."""
    return f"http://{iid}:8010/v1/attestation"


def spec(iid: str, role: Role) -> EngineSpec:
    """Engine entry of an engine of the test fleet with an attestation sidecar."""
    return EngineSpec(iid, f"http://{iid}:8000", role, attestation_url=sidecar_url(iid))


def engine_url(url: str) -> str:
    """URL of the engine whose sidecar has an attestation URL."""
    return url.replace(":8010/v1/attestation", ":8000")


def signed(payload: dict, nonce: str | None, url: str, engine: str | None = None) -> dict:
    """Payload signed with the fleet's key."""
    return sign(payload, ATTESTATION_KEY.encode(), nonce, url, engine or engine_url(url))


def attestation(built: EngineContract) -> dict:
    """Attestation payload of an engine of the test fleet that runs a build."""
    document = AttestationDocument(built, dict.fromkeys(built.fields(), "launch"), {"args": []})
    return make_attestation(document, EngineIdentity(built.engine_version, STARTED))


def digest(built: EngineContract) -> str:
    """Generation digest of an engine of the test fleet that runs a build."""
    return binding_digest(attestation(built))


def measured(tmp_path: Path, builds: dict[str, EngineContract]) -> None:
    """Write a measured profile for each engine, bound to the generation of its build."""
    store = ProfileStore(tmp_path / "profiles.json", load=False)
    for iid, built in builds.items():
        fit = (1e-7, 1e-4, 0.02, 1e-4, 0.01)
        store.put(Profile(iid, *fit, generation_digest=digest(built), **DECODE_FIT))


def calibrated(cfg: FleetConfig, built: EngineContract, engines: Sequence[EngineSpec]) -> dict:
    """Calibration document of engines that run a build."""
    iids = [spec.iid for spec in engines]
    starts = dict.fromkeys(iids, STARTED)
    generations = dict.fromkeys(iids, digest(built))
    document = fleet_calibration(
        dataclasses.replace(cfg, engines=list(engines)), starts, generations
    )
    document["contract_fingerprint"] = built.fingerprint()
    return document


def write_calibration(
    router: NarwhalRouter,
    path: Path,
    next_engines: Collection[str] = (),
    joining: Collection[str] = (),
) -> None:
    """Write the calibration file of a router's members and joining engines and its next build."""
    cfg, builds = router.cfg, router.builds
    members = [*router.membership.specs, *(spec(iid, Role.DECODE) for iid in joining)]
    document = calibrated(cfg, builds.current, members)
    if next_engines:
        upgraded = [spec(iid, Role.DECODE) for iid in next_engines]
        document["builds"] = {builds.next.fingerprint(): calibrated(cfg, builds.next, upgraded)}
    path.write_text(json.dumps(document))
    cfg.first_token_calibration_path = path


@pytest.fixture
def engine_requests() -> list[httpx.Request]:
    """Requests that the fake engines and sidecars received."""
    return []


@pytest.fixture
def serve(contract, engine_requests):
    """Make a transport for engines whose sidecars sign their attestation with a signer."""

    def make(signer, built=contract) -> httpx.MockTransport:
        payload = attestation(built)

        def handle(request: httpx.Request) -> httpx.Response:
            engine_requests.append(request)
            if request.url.path == "/v1/attestation":
                url = str(request.url.copy_with(query=None))
                return httpx.Response(
                    200, json=signer(payload, request.url.params.get("nonce"), url)
                )
            if request.url.path in ("/version", "/server_info"):
                return httpx.Response(200, json={"version": built.engine_version})
            if request.url.path == "/v1/process":
                return httpx.Response(200, json={"process_start_time_seconds": STARTED})
            if request.url.path == "/metrics":
                return httpx.Response(200, text=f"process_start_time_seconds {STARTED}\n")
            return httpx.Response(404)

        return httpx.MockTransport(handle)

    return make


@pytest.fixture
def attested_router(make_router, contract, attestation_key, monkeypatch):
    """Make a router of attested engines with an engine key, over a transport."""
    monkeypatch.setenv("NARWHAL_TEST_ENGINE_KEY", "c3" * 32)

    def make(transport: httpx.MockTransport, fleet=ENGINES, **overrides):
        engines = [
            EngineSpec(iid, f"http://{iid}:8000", role=role, attestation_url=sidecar_url(iid))
            for iid, role in fleet
        ]
        return make_router(
            transport,
            engines=engines,
            engine_contract=contract,
            attestation_key_path=attestation_key,
            engine_api_key_env="NARWHAL_TEST_ENGINE_KEY",
            **overrides,
        )

    return make


@pytest.fixture
def build_transport(serve, upgrade) -> Callable[[Collection[str]], httpx.MockTransport]:
    """Make a transport for signed engines that run the next build on the named hosts."""
    current, upgraded = serve(signed), serve(signed, upgrade)

    def make(serving: Collection[str]) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "m"}]})
            if path == "/v1/completions":
                return httpx.Response(200, json={"choices": [{"text": "x"}]})
            if path == "/pd_role_switch":
                return httpx.Response(200, json={"success": True})
            return (upgraded if request.url.host in serving else current).handle_request(request)

        return httpx.MockTransport(handle)

    return make


@pytest.fixture
def resumed() -> list[str]:
    """Engines whose roles the fake checks resumed."""
    return []


@pytest.fixture
def fake_checks(monkeypatch, resumed) -> Callable[..., list[tuple[str, str]]]:
    """Function that passes a router's health, role and profile checks and records its handoffs."""

    def patch(
        router: NarwhalRouter, broken: Collection[tuple[str, str]] = ()
    ) -> list[tuple[str, str]]:
        handoffs: list[tuple[str, str]] = []

        async def healthy(url: str) -> bool:
            return True

        async def resume_role(iid: str) -> None:
            resumed.append(iid)

        async def start_handoff(url: str, *args: Any, **kwargs: Any) -> str:
            return url

        async def decode_handoff(producer: str, url: str, *args: Any, **kwargs: Any):
            pair = (httpx.URL(producer).host, httpx.URL(url).host)
            handoffs.append(pair)
            if pair in broken:
                raise EngineError("decode", url, 502, "test handoff failed")
            yield [parse_event('data: {"choices": [{"text": "x"}]}')]

        monkeypatch.setattr(router.engines, "healthy", healthy)
        monkeypatch.setattr(router, "resume_role", resume_role)
        monkeypatch.setattr(router.engines, "start_handoff", start_handoff)
        monkeypatch.setattr(router.engines, "decode_handoff", decode_handoff)
        monkeypatch.setattr(readmission, "profile_generation_problems", lambda *a, **k: [])
        return handoffs

    return patch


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
