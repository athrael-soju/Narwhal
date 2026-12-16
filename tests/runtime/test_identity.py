"""Tests for the router's attestation, identity and readmission checks of engines."""

from __future__ import annotations

import dataclasses
import errno
import json
from pathlib import Path

import httpx
import pytest

from narwhal.config import EngineContract, EngineSpec, FleetConfig
from narwhal.engines.attestation import AttestationDocument, EngineIdentity, make_attestation
from narwhal.engines.attestation import sign_attestation as sign
from narwhal.engines.stream import parse_event
from narwhal.engines.wire import LocalFailure
from narwhal.profiling.generation import binding_digest
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.runtime.lifecycle import identity, join, readmission
from narwhal.runtime.lifecycle.identity import (
    allow_profile_recovery,
    attest_member,
    capture_process_identities,
    check_process_identities,
)
from narwhal.runtime.lifecycle.join import join_pair
from narwhal.runtime.lifecycle.readmission import _Readmission, validate_readmission
from narwhal.runtime.lifecycle.records import ValidationOutcome
from narwhal.serving.lifecycle_api import _drain
from narwhal.serving.schemas import DrainIn
from narwhal.serving.startup import check_startup
from narwhal.types import Role

from ..conftest import ATTESTATION_KEY, fleet_calibration, out_of_descriptors
from .conftest import DECODE_FIT, ENGINES

pytestmark = pytest.mark.anyio
STARTED = 1_700_000_000.5
# A nonce that a router sent in an earlier read, recorded with the reply.
RECORDED = "1e" * 32


def sidecar_url(iid: str) -> str:
    """Attestation URL of an engine of the test fleet."""
    return f"http://{iid}:8010/v1/attestation"


def engine_url(url: str) -> str:
    """URL of the engine whose sidecar has an attestation URL."""
    return url.replace(":8010/v1/attestation", ":8000")


def signed(payload: dict, nonce: str | None, url: str, engine: str | None = None) -> dict:
    """Payload signed with the fleet's key."""
    return sign(payload, ATTESTATION_KEY.encode(), nonce, url, engine or engine_url(url))


def bad_signature(payload: dict, nonce: str | None, url: str) -> dict:
    """Payload whose signature was changed."""
    reply = signed(payload, nonce, url)
    reply["signature"]["hmac_sha256"] = "0" * 64
    return reply


SIGNERS = {
    "unsigned": lambda payload, nonce, url: payload,
    "bad-signature": bad_signature,
    "another-key": lambda payload, nonce, url: sign(
        payload, b"6b" * 32, nonce, url, engine_url(url)
    ),
    "replayed": lambda payload, nonce, url: signed(payload, RECORDED, url),
    "relayed": lambda payload, nonce, url: signed(payload, nonce, sidecar_url("d1")),
    "another-engine": lambda payload, nonce, url: signed(payload, nonce, url, "http://d9:8000"),
}


@pytest.fixture
def engine_requests() -> list[httpx.Request]:
    """Requests that the fake engines and sidecars received."""
    return []


def attestation(built: EngineContract) -> dict:
    """Attestation payload of an engine of the test fleet that runs a build."""
    document = AttestationDocument(built, dict.fromkeys(built.fields(), "launch"), {"args": []})
    return make_attestation(document, EngineIdentity(built.engine_version, STARTED))


def digest(built: EngineContract) -> str:
    """Generation digest of an engine of the test fleet that runs a build."""
    return binding_digest(attestation(built))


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


async def test_a_signed_attestation_over_the_router_nonce_passes(attested_router, serve):
    router = attested_router(serve(signed))

    attested = await attest_member(router, router.membership.spec("d0"))

    assert attested.failures == ()
    assert attested.identity.process_start_time_seconds == STARTED


async def test_bound_engine_attests_next_build(attested_router, serve, upgrade):
    router = attested_router(serve(signed, upgrade))
    router.builds.accept(upgrade, ["d0"])

    bound = await attest_member(router, router.membership.spec("d0"))
    unbound = await attest_member(router, router.membership.spec("d1"))

    assert bound.failures == ()
    assert any("contract.engine_version is '0.2'" in failure for failure in unbound.failures)
    assert router.state()["membership"]["builds"] == {
        "p0": "current",
        "d0": "next",
        "d1": "current",
    }
    assert router.scheduler.builds == {"p0": "current", "d0": "next", "d1": "current"}


@pytest.fixture
def rollout(attested_router, serve, upgrade, monkeypatch):
    """Make a router of p0, d0, d1 and p1 whose bound engines serve the next build."""
    current, upgraded = serve(signed), serve(signed, upgrade)

    def make(serving: tuple[str, ...], recorded: tuple[str, ...], refused: int = 0):
        reads = []

        def handle(request: httpx.Request) -> httpx.Response:
            host, path = request.url.host, request.url.path
            if path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "m"}]})
            if path == "/v1/completions":
                return httpx.Response(200, json={"choices": [{"text": "x"}]})
            if path == "/pd_role_switch":
                return httpx.Response(200, json={"success": True})
            if (host, path) == ("d0", "/v1/attestation"):
                reads.append(host)
                if len(reads) <= refused:
                    raise httpx.ConnectError("refused", request=request)
            return (upgraded if host in serving else current).handle_request(request)

        transport = httpx.MockTransport(handle)
        fleet = (*ENGINES, ("p1", Role.PREFILL))
        router = attested_router(transport, fleet, backend="sglang", connector="mooncake")
        router.builds.accept(upgrade, list(serving))
        for iid in recorded:
            router.builds.record(iid, upgrade)
        handoffs: list[tuple[str, str]] = []

        async def healthy(url: str) -> bool:
            return True

        async def resume_role(iid: str) -> None:
            return None

        async def start_handoff(url, *args, **kwargs):
            return url

        async def decode_handoff(producer, url, *args, **kwargs):
            handoffs.append((httpx.URL(producer).host, httpx.URL(url).host))
            yield [parse_event('data: {"choices": [{"text": "x"}]}')]

        monkeypatch.setattr(router.engines, "healthy", healthy)
        monkeypatch.setattr(router, "resume_role", resume_role)
        monkeypatch.setattr(router.engines, "start_handoff", start_handoff)
        monkeypatch.setattr(router.engines, "decode_handoff", decode_handoff)
        monkeypatch.setattr(readmission, "profile_generation_problems", lambda *a, **k: [])
        return router, transport, handoffs

    return make


async def test_readmission_learns_build_past_stale_trusted_start(rollout):
    router, transport, handoffs = rollout(("p0", "d0"), ("p0",))
    router.scheduler.eject("d0", "process_identity")
    router.trust.grant("http://d0:8000", STARTED - 60)

    await validate_readmission(router, ["d0"], wave=False, transport=transport)

    assert router.builds.build("d0") == "next"
    assert handoffs == [("p0", "d0")]


async def test_readmission_peers_share_build(rollout):
    router, transport, handoffs = rollout(("p1", "d0"), ("p1",))
    router.scheduler.eject("d0", "process_identity")

    await validate_readmission(router, ["d0"], wave=False, transport=transport)

    assert handoffs == [("p1", "d0")]


async def test_readmission_fails_pair_across_builds(rollout):
    router, transport, handoffs = rollout(("p1", "d0"), ("p1",), refused=1)
    router.scheduler.eject("d0", "process_identity")

    outcome = await validate_readmission(router, ["d0"], wave=False, transport=transport)

    assert outcome.failures["d0"] == ["fabric p0->d0: the engines run different builds"]
    assert handoffs == []


async def test_wave_readmission_pairs_engines_of_one_build(rollout):
    router, transport, handoffs = rollout(("p0", "d0"), ("p0",))

    outcome = await validate_readmission(
        router, ["p0", "d0", "d1", "p1"], wave=True, transport=transport
    )

    assert outcome.passed
    assert handoffs == [("p0", "d0"), ("p1", "d1")]


async def test_wave_readmission_fails_engine_without_peer_of_its_build(rollout):
    router, transport, handoffs = rollout(("p0", "d0"), ("p0",))

    outcome = await validate_readmission(router, ["d0", "d1", "p1"], wave=True, transport=transport)

    assert outcome.failures == {
        "d0": ["fabric validation requires a peer of its build in the wave"]
    }
    assert handoffs == []


def measured(tmp_path: Path, builds: dict[str, EngineContract]) -> None:
    """Write a measured profile for each engine, bound to the generation of its build."""
    store = ProfileStore(tmp_path / "profiles.json", load=False)
    for iid, built in builds.items():
        fit = (1e-7, 1e-4, 0.02, 1e-4, 0.01)
        store.put(Profile(iid, *fit, generation_digest=digest(built), **DECODE_FIT))


def joining() -> tuple[EngineSpec, EngineSpec]:
    """Entries of p9 and d9, a prefill and a decode engine that join as a pair."""
    return tuple(  # type: ignore[return-value]
        EngineSpec(iid, f"http://{iid}:8000", role, attestation_url=sidecar_url(iid))
        for iid, role in (("p9", Role.PREFILL), ("d9", Role.DECODE))
    )


async def test_pair_join_reads_signed_attestation_of_next_build(
    attested_router, serve, contract, upgrade, monkeypatch, tmp_path
):
    current, upgraded = serve(signed), serve(signed, upgrade)

    def handle(request: httpx.Request) -> httpx.Response:
        joins = request.url.host in ("p9", "d9")
        return (upgraded if joins else current).handle_request(request)

    builds = {"p0": contract, "d0": contract, "d1": contract, "p9": upgrade, "d9": upgrade}
    measured(tmp_path, builds)
    transport = httpx.MockTransport(handle)
    router = attested_router(transport)
    router.builds.accept(upgrade, ["p9", "d9"])

    async def validated(router, engines, **options):
        return ValidationOutcome(starts=dict.fromkeys(engines, STARTED))

    monkeypatch.setattr(join, "validate_readmission", validated)

    outcomes = await join_pair(router, joining(), transport=transport)

    assert [outcome.failures for outcome in outcomes] == [[], []]
    assert router.scheduler.builds == {
        **dict.fromkeys(["p0", "d0", "d1"], "current"),
        "p9": "next",
        "d9": "next",
    }


async def test_pair_join_refuses_signed_attestation_of_current_build(
    attested_router, serve, upgrade
):
    transport = serve(signed)
    router = attested_router(transport)
    router.builds.accept(upgrade, ["p9", "d9"])

    outcomes = await join_pair(router, joining(), transport=transport)

    assert [outcome.joined for outcome in outcomes] == [False, False]
    assert outcomes[1].failures == ["d9 runs the current build, not the next one"]


def calibrated(cfg: FleetConfig, built: EngineContract, *iids: str) -> dict:
    """Calibration document of engines of the test fleet that run a build."""
    engines = [spec for spec in cfg.engines if spec.iid in iids]
    starts = dict.fromkeys(iids, STARTED)
    generations = dict.fromkeys(iids, digest(built))
    document = fleet_calibration(dataclasses.replace(cfg, engines=engines), starts, generations)
    document["contract_fingerprint"] = built.fingerprint()
    return document


async def test_startup_checks_bound_engines_against_next_build(
    attested_router, serve, contract, upgrade, tmp_path
):
    current, upgraded = serve(signed), serve(signed, upgrade)

    def handle(request: httpx.Request) -> httpx.Response:
        bound = request.url.host in ("p1", "d1")
        return (upgraded if bound else current).handle_request(request)

    measured(tmp_path, {"p0": contract, "d0": contract, "p1": upgrade, "d1": upgrade})
    path = tmp_path / "calibration.json"
    fleet = (("p0", Role.PREFILL), ("d0", Role.DECODE), ("p1", Role.PREFILL), ("d1", Role.DECODE))
    router = attested_router(httpx.MockTransport(handle), fleet, first_token_calibration_path=path)
    router.builds.accept(upgrade, ["p1", "d1"])
    for iid in ("p1", "d1"):
        router.builds.record(iid, upgrade)
    document = calibrated(router.cfg, contract, "p0", "d0")
    document["builds"] = {upgrade.fingerprint(): calibrated(router.cfg, upgrade, "p1", "d1")}
    path.write_text(json.dumps(document))

    await check_startup(router, standby=False)

    assert router.first_token_calibration.engines == dict.fromkeys(
        ["p0", "d0", "p1", "d1"], "measured"
    )


@pytest.mark.parametrize("signer", sorted(SIGNERS))
async def test_an_engine_whose_attestation_signature_fails_leaves_placement_without_the_key(
    attested_router, serve, engine_requests, signer
):
    router = attested_router(serve(SIGNERS[signer]))
    router.trust.grant("http://d0:8000", STARTED)

    excluded = await check_process_identities(router, ["d0"])

    assert excluded == ["d0"]
    assert "d0" in router.scheduler.ejected
    assert not router.trust.allows("http://d0:8000")
    assert router.lifecycle.events[-1]["reason"].startswith("attestation: attestation")
    assert engine_requests
    assert all("authorization" not in request.headers for request in engine_requests)


@pytest.mark.parametrize(
    ("error", "excluded"),
    [
        pytest.param(out_of_descriptors, [], id="out-of-descriptors"),
        pytest.param(lambda: httpx.ConnectError("refused"), ["d0"], id="refused"),
    ],
)
async def test_identity_check_ejects_only_on_engine_failure(attested_router, error, excluded):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise error()

    router = attested_router(httpx.MockTransport(refuse))
    router.trust.grant("http://d0:8000", STARTED)

    assert await check_process_identities(router, ["d0"]) == excluded
    assert sorted(router.scheduler.ejected) == excluded
    assert router.trust.allows("http://d0:8000") is not bool(excluded)


@pytest.fixture
def profiled(monkeypatch) -> None:
    """Treat every attested engine as matching its profiles."""
    monkeypatch.setattr(identity, "profile_generation_problems", lambda *args, **kwargs: [])


def exhausted(transport: httpx.MockTransport) -> tuple[httpx.MockTransport, list[bool]]:
    """Transport that fails as a router out of descriptors while its flag list is not empty."""
    flag = [True]

    def handle(request: httpx.Request) -> httpx.Response:
        if flag:
            raise out_of_descriptors()
        return transport.handler(request)

    return httpx.MockTransport(handle), flag


async def test_untrusted_engine_waits_for_deferred_identity_check(attested_router, serve, profiled):
    transport, flag = exhausted(serve(signed))
    router = attested_router(transport)

    assert await check_process_identities(router, ["d0"]) == []
    assert "d0" in router.scheduler.availability.unattested
    assert not router.scheduler.ejected

    flag.clear()

    assert await check_process_identities(router, ["d0"]) == []
    assert "d0" not in router.scheduler.availability.unattested
    assert router.trust.allows("http://d0:8000")


async def test_identity_check_defers_when_client_open_fails(attested_router, serve, monkeypatch):
    router = attested_router(serve(signed))
    router.trust.grant("http://d0:8000", STARTED)

    def no_client(*args, **kwargs):
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(httpx, "AsyncClient", no_client)

    assert await check_process_identities(router, ["d0"]) == []
    assert router.trust.allows("http://d0:8000")


async def test_identity_check_holds_engine_when_role_switch_blocked(
    attested_router, serve, profiled, monkeypatch
):
    router = attested_router(serve(signed))

    async def resume_role(iid: str) -> str:
        return LocalFailure("ConnectError: [Errno 24] Too many open files")

    monkeypatch.setattr(router, "resume_role", resume_role)

    assert await check_process_identities(router, ["d0"]) == []
    assert "d0" in router.scheduler.availability.unattested
    assert not router.scheduler.ejected


FAILURES = {
    "out-of-descriptors": out_of_descriptors,
    "refused": lambda: httpx.ConnectError("refused"),
}


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        ("out-of-descriptors", "ran out of local resources"),
        ("no-client", "ran out of local resources"),
        ("refused", "process identity unreadable: ConnectError"),
    ],
    ids=["out-of-descriptors", "no-client", "refused"],
)
async def test_drain_returns_503_on_failed_identity_capture(
    attested_router, serve, monkeypatch, failure, error
):
    inner = serve(signed)
    failing = [failure]

    def handle(request: httpx.Request) -> httpx.Response:
        if failing and failure in FAILURES:
            raise FAILURES[failure]()
        return inner.handler(request)

    router = attested_router(httpx.MockTransport(handle))
    real = httpx.AsyncClient
    if failure == "no-client":

        def no_client(*args, **kwargs):
            raise OSError(errno.EMFILE, "Too many open files")

        monkeypatch.setattr(httpx, "AsyncClient", no_client)

    response = await _drain(router, ["d0"], DrainIn(engines=["d0"]))

    assert response.status_code == 503
    assert error in json.loads(response.body)["error"]
    assert router.lifecycle.records["d0"].state == "blocked"
    assert "d0" not in router.scheduler.ejected
    failing.clear()
    monkeypatch.setattr(httpx, "AsyncClient", real)

    response = await _drain(router, ["d0"], DrainIn(engines=["d0"]))

    assert response.status_code == 200
    assert router.lifecycle.records["d0"].old_process_start == STARTED


async def test_drain_capture_propagates_non_local_os_error(attested_router, serve, monkeypatch):
    router = attested_router(serve(signed))

    def no_client(*args, **kwargs):
        raise FileNotFoundError(errno.ENOENT, "no such file")

    monkeypatch.setattr(httpx, "AsyncClient", no_client)

    with pytest.raises(FileNotFoundError):
        await capture_process_identities(
            router.cfg,
            ["d0"],
            specs=router.membership.by_id(),
            transport=router.lifecycle_transport,
        )


@pytest.fixture
def key_unreadable(monkeypatch):
    """Make reads of a file fail with an error number."""

    def make(path: Path, number: int) -> None:
        read = Path.read_text

        def read_text(self: Path, *args, **kwargs) -> str:
            if self == path:
                raise OSError(number, "unreadable")
            return read(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)

    return make


@pytest.mark.parametrize(
    ("number", "excluded"),
    [(errno.EMFILE, []), (errno.EACCES, ["d0"])],
    ids=["out-of-descriptors", "denied"],
)
async def test_router_reuses_last_key_only_on_emfile(
    attested_router, serve, profiled, key_unreadable, number, excluded
):
    router = attested_router(serve(signed))
    router.trust.grant("http://d0:8000", STARTED)
    assert await check_process_identities(router, ["d0"]) == []
    key_unreadable(router.cfg.attestation_key_path, number)
    router.trust.revoke("http://d0:8000")

    assert await check_process_identities(router, ["d0"]) == excluded
    assert router.trust.allows("http://d0:8000") is not bool(excluded)
    assert "d0" not in router.scheduler.availability.unattested


async def test_rotated_attestation_key_applies_live(attested_router, serve, profiled):
    router = attested_router(serve(signed))
    router.trust.grant("http://d0:8000", STARTED)
    assert await check_process_identities(router, ["d0"]) == []
    router.cfg.attestation_key_path.write_text("6b" * 32)

    assert await check_process_identities(router, ["d0"]) == ["d0"]


@pytest.mark.parametrize(
    ("error", "ejected"),
    [
        pytest.param(out_of_descriptors, [], id="out-of-descriptors"),
        pytest.param(lambda: httpx.ConnectError("refused"), ["d0"], id="refused"),
    ],
)
async def test_profile_check_ejects_only_on_engine_failure(
    attested_router, tmp_path, error, ejected
):
    store = ProfileStore(tmp_path / "profiles.json", load=False)
    store.put(Profile("d0", 1e-7, 1e-4, 0.02, 1e-4, 0.01, **DECODE_FIT))

    def refuse(request: httpx.Request) -> httpx.Response:
        raise error()

    router = attested_router(httpx.MockTransport(refuse))

    assert await allow_profile_recovery(router, "d0") is False
    assert sorted(router.scheduler.ejected) == ejected


@pytest.fixture
def validation(attested_router, monkeypatch):
    """Make a readmission of d0 with p0 as its peer, over a transport, with healthy engines."""

    def make(transport: httpx.MockTransport, health: bool | None = True) -> _Readmission:
        router = attested_router(transport)

        async def healthy(url: str) -> bool | None:
            return health

        monkeypatch.setattr(router.engines, "healthy", healthy)
        for spec in router.membership:
            router.trust.grant(spec.url, STARTED)
        gates = _Readmission(router, ["d0"], False, transport, (), None)
        gates.participants = [router.membership.spec("d0"), router.membership.spec("p0")]
        return gates

    return make


@pytest.mark.parametrize(
    ("error", "trusted", "inconclusive"),
    [
        pytest.param(out_of_descriptors, True, True, id="out-of-descriptors"),
        pytest.param(lambda: httpx.ConnectError("refused"), False, False, id="refused"),
    ],
)
async def test_readmission_keeps_unreadable_peer_trust(validation, error, trusted, inconclusive):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise error()

    gates = validation(httpx.MockTransport(refuse))
    peer = gates.router.membership.spec("p0")

    async with httpx.AsyncClient(transport=gates.transport) as client:
        await gates._attest(client, peer, {})

    assert gates.router.trust.allows(peer.url) is trusted
    assert gates.outcome.inconclusive is inconclusive


async def test_readmission_inconclusive_on_health_check_error(validation, serve):
    gates = validation(serve(signed), health=None)
    target = gates.router.membership.spec("d0")

    async with httpx.AsyncClient(transport=gates.transport) as client:
        await gates._attest(client, target, {})

    assert gates.outcome.inconclusive
    assert "health check could not run" in gates.outcome.failures["d0"][0]


@pytest.mark.parametrize(
    ("error", "ejected"),
    [
        pytest.param(out_of_descriptors, [], id="out-of-descriptors"),
        pytest.param(lambda: httpx.ConnectError("refused"), ["d0", "p0"], id="refused"),
    ],
)
async def test_readmission_ejects_only_on_identity_failure(validation, monkeypatch, error, ejected):
    gates = validation(httpx.MockTransport(lambda request: httpx.Response(404)))

    async def unread(*args, **kwargs):
        raise error()

    monkeypatch.setattr(readmission, "read_attestation", unread)

    assert await gates._identities_unchanged() is False
    assert sorted(gates.router.scheduler.ejected) == ejected


def failing(transport: httpx.MockTransport, path: str, error) -> httpx.MockTransport:
    """Transport that raises an error for requests to a path and passes the rest on."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == path:
            raise error()
        return transport.handler(request)

    return httpx.MockTransport(handle)


LEG_ERRORS = [
    pytest.param(out_of_descriptors, True, id="out-of-descriptors"),
    pytest.param(lambda: httpx.ConnectError("refused"), False, id="refused"),
]


@pytest.mark.parametrize(("error", "inconclusive"), LEG_ERRORS)
async def test_readmission_inconclusive_on_model_list_error(
    validation, serve, monkeypatch, error, inconclusive
):
    monkeypatch.setattr(readmission, "profile_generation_problems", lambda *a, **k: [])
    gates = validation(failing(serve(signed), "/v1/models", error))

    async with httpx.AsyncClient(transport=gates.transport) as client:
        await gates._attest(client, gates.router.membership.spec("d0"), {})

    assert gates.outcome.inconclusive is inconclusive
    assert "model list" in gates.outcome.failures["d0"][0]


@pytest.mark.parametrize(("error", "inconclusive"), LEG_ERRORS)
async def test_readmission_inconclusive_on_generation_error(validation, serve, error, inconclusive):
    gates = validation(failing(serve(signed), "/v1/completions", error))
    target = gates.router.membership.spec("d0")
    gates.identities["d0"] = EngineIdentity("1", STARTED)

    async with httpx.AsyncClient(transport=gates.transport) as client:
        await gates._check_target(client, target)

    assert gates.outcome.inconclusive is inconclusive
    assert "generation" in gates.outcome.failures["d0"][0]


@pytest.mark.parametrize(
    ("switched", "inconclusive"),
    [
        pytest.param(LocalFailure("ConnectError: [Errno 24]"), True, id="out-of-descriptors"),
        pytest.param("engine refused the role", False, id="refused"),
    ],
)
async def test_readmission_role_switch_error_is_local(
    validation, serve, monkeypatch, switched, inconclusive
):
    monkeypatch.setattr(readmission, "profile_generation_problems", lambda *a, **k: [])
    gates = validation(serve(signed))

    async def resume_role(iid: str) -> str:
        return switched

    monkeypatch.setattr(gates.router, "resume_role", resume_role)

    async with httpx.AsyncClient(transport=gates.transport) as client:
        await gates._attest(client, gates.router.membership.spec("d0"), {})

    assert gates.outcome.local.get("d0", 0) == int(inconclusive)
    assert "role switch" in gates.outcome.failures["d0"][0]


@pytest.mark.parametrize(("error", "inconclusive"), LEG_ERRORS)
async def test_readmission_inconclusive_on_handoff_error(
    validation, serve, monkeypatch, error, inconclusive
):
    gates = validation(serve(signed))
    gates.by_id = gates.router.membership.by_id()

    async def unchanged() -> bool:
        return True

    async def start_handoff(*args, **kwargs):
        raise error()

    monkeypatch.setattr(gates, "_identities_unchanged", unchanged)
    monkeypatch.setattr(gates.router.engines, "start_handoff", start_handoff)

    assert await gates._handoff("p0", "d0", {})

    assert gates.outcome.inconclusive is inconclusive
    assert sorted(gates.outcome.failures) == ["d0", "p0"]
    assert sum(gates.outcome.fabric.values()) == (0 if inconclusive else 2)


@pytest.mark.parametrize(
    ("number", "raised"),
    [(errno.EMFILE, None), (errno.ENOENT, FileNotFoundError)],
    ids=["out-of-descriptors", "missing-file"],
)
async def test_readmission_inconclusive_on_client_open_error(
    validation, serve, monkeypatch, number, raised
):
    gates = validation(serve(signed))

    def no_client(*args, **kwargs):
        raise OSError(number, "no client")

    monkeypatch.setattr(readmission.httpx, "AsyncClient", no_client)

    if raised is not None:
        with pytest.raises(raised):
            await gates.run()
        return
    outcome = await gates.run()

    assert outcome.inconclusive
    assert "validation could not start" in outcome.failures["d0"][0]


@pytest.mark.parametrize(("health", "inconclusive"), [(None, True), (False, False)])
async def test_readmission_inconclusive_on_final_health_error(
    validation, serve, monkeypatch, health, inconclusive
):
    gates = validation(serve(signed))

    async def passed(*args, **kwargs) -> bool:
        return True

    async def nothing(*args, **kwargs) -> None:
        return None

    async def healthy(url: str) -> bool | None:
        return health

    for name in ("_attest", "_check_target"):
        monkeypatch.setattr(gates, name, nothing)
    for name in ("_handoff", "_identities_unchanged"):
        monkeypatch.setattr(gates, name, passed)
    monkeypatch.setattr(gates, "_fabric_pairs", lambda: True)
    monkeypatch.setattr(gates.router.engines, "healthy", healthy)

    outcome = await gates.run()

    assert outcome.inconclusive is inconclusive
    assert "final health" in outcome.failures["d0"][0]
