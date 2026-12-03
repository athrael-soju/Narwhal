"""Tests for the reach, calibration, contract, model, pace and tokenize gates."""

from __future__ import annotations

import httpx
import pytest

from narwhal.diagnostics.check.engines import (
    colocated_restart_risk,
    gate_calibration,
    gate_contract,
    gate_model,
    gate_pace,
    gate_reach,
    gate_tokenize,
)
from narwhal.diagnostics.check.report import Report
from narwhal.engines.attestation import AttestationDocument, EngineIdentity, make_attestation

SIDECAR = "http://sidecar/{}"
IIDS = ("p0", "d0")


def attestation(cfg, version="1.0.0", model="m-1") -> dict:
    """Attestation payload of an engine for the contract of a fleet."""
    names = ("engine_version", "connector", "enforce_handshake_compat")
    document = AttestationDocument(
        cfg.engine_contract, dict.fromkeys(names, "launch"), {"model_sha256": model}
    )
    return make_attestation(document, EngineIdentity(version, 100.0))


@pytest.mark.anyio
async def test_reach_keeps_the_engines_that_answer_health(load_fleet, fleet, engine_client):
    rep = Report()

    live = await gate_reach(load_fleet(fleet), engine_client, rep)

    assert live == {"p0"}
    assert rep.failed == ["d0 /health did not answer 200"]


@pytest.mark.parametrize(
    ("path", "status"),
    [
        pytest.param(None, "uncalibrated", id="unset"),
        pytest.param("missing.json", "rejected", id="unreadable"),
    ],
)
@pytest.mark.anyio
async def test_the_calibration_gate_warns_without_evidence_and_fails_unreadable_evidence(
    load_fleet, fleet, tmp_path, path, status
):
    settings = {} if path is None else {"engine.first_token_calibration_path": str(tmp_path / path)}
    cfg = load_fleet(fleet, settings)
    rep = Report()

    check = await gate_calibration(cfg, rep)

    assert check.status == rep.calibration["status"] == status
    assert (len(rep.warnings), len(rep.failed)) == ((1, 0) if path is None else (0, 1))


@pytest.mark.parametrize(
    ("live", "routes", "unsafe", "outcome"),
    [
        pytest.param({"p0", "d0"}, {}, set(), "no engine_contract declared", id="matching"),
        pytest.param(
            {"p0", "d0"}, {"p0/version": {"version": "2"}}, {"p0", "d0"}, "mixed", id="mixed"
        ),
        pytest.param({"p0", "d0"}, {"p0/version": 500}, set(), "p0 vLLM version", id="unreadable"),
        pytest.param({"p0"}, {}, set(), "d0 contract: unreachable", id="unreachable"),
    ],
)
@pytest.mark.anyio
async def test_the_contract_gate_without_a_contract_compares_live_versions(
    load_fleet, fleet, transport, engine_routes, live, routes, unsafe, outcome
):
    cfg = load_fleet(fleet)
    served = transport(engine_routes("p0") | engine_routes("d0") | routes)
    rep = Report()

    found = await gate_contract(cfg, live, rep, served)

    assert found == unsafe
    assert any(outcome in line for line in rep.failed + rep.skipped)


@pytest.mark.parametrize(
    ("answers", "unsafe", "problem"),
    [
        pytest.param({}, set(), None, id="attested"),
        pytest.param(
            {"p0/version": {"version": "2"}}, {"p0", "d0"}, "expected 1.0.0", id="version"
        ),
        pytest.param({"sidecar/p0": 500}, {"p0"}, "p0 attestation unreadable", id="unreadable"),
        pytest.param({"sidecar/p0": "version"}, {"p0"}, "p0 attestation: engine", id="mismatch"),
        pytest.param({"sidecar/p0": "model"}, {"p0", "d0"}, "model_sha256 differs", id="model"),
    ],
)
@pytest.mark.anyio
async def test_the_contract_gate_verifies_each_engine_attestation_against_the_contract(
    load_fleet, fleet, contract, transport, engine_routes, answers, unsafe, problem
):
    sidecars = {f"engines.{n}.attestation_url": SIDECAR.format(i) for n, i in enumerate(IIDS)}
    cfg = load_fleet(fleet, {"engine_contract": contract} | sidecars)
    payloads = {"version": attestation(cfg, version="0.9"), "model": attestation(cfg, model="m-2")}
    routes = {"sidecar/p0": attestation(cfg), "sidecar/d0": attestation(cfg)}
    routes |= {
        path: payloads[answer] if isinstance(answer, str) else answer
        for path, answer in answers.items()
    }
    rep = Report()

    found = await gate_contract(
        cfg, {"p0", "d0"}, rep, transport(engine_routes("p0") | engine_routes("d0") | routes)
    )

    assert found == unsafe
    assert any(problem in line for line in rep.failed) if problem else rep.failed == []


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        pytest.param({"data": [{"id": "test-model"}]}, None, id="serves"),
        pytest.param({"data": [{"id": "other"}]}, "d0 serves ['other']", id="other-model"),
        pytest.param("not json", "d0 /v1/models unreadable", id="unreadable"),
    ],
)
@pytest.mark.anyio
async def test_the_model_gate_requires_each_engine_to_serve_the_fleet_model(
    load_fleet, fleet, transport, answer, problem
):
    cfg = load_fleet(fleet)
    routes = {"p0/v1/models": {"data": [{"id": "test-model"}]}, "d0/v1/models": answer}
    rep = Report()

    incompatible = await gate_model(cfg, {"p0", "d0"}, rep, transport(routes))

    assert incompatible == (set() if problem is None else {"d0"})
    assert [problem in line for line in rep.failed] == ([] if problem is None else [True])


@pytest.fixture
def three_engines(fleet, change):
    """Fleet document with a third engine, e0."""
    return change(fleet, {"engines.2": {"iid": "e0", "url": "http://e0:8000"}})


@pytest.fixture
def timed(transport, clock):
    """Build a transport whose completions advance the fake clock by a time for each host."""

    def build(seconds: dict[str, float], answer: object = None):
        def complete(request: httpx.Request) -> object:
            clock.now += seconds[request.url.host]
            return answer if answer is not None else {"usage": {"prompt_tokens": 4096}}

        return transport({f"{host}/v1/completions": complete for host in seconds})

    return build


@pytest.mark.anyio
async def test_pace_fails_an_engine_slower_than_the_fleet_median(load_fleet, three_engines, timed):
    cfg = load_fleet(three_engines)
    rep = Report()

    slow = await gate_pace(
        cfg, {"p0", "d0", "e0"}, rep, transport=timed({"p0": 1.0, "d0": 1.0, "e0": 5.0})
    )

    assert slow == {"e0"}
    assert [line.split()[0] for line in rep.failed] == ["e0"]


@pytest.mark.parametrize(
    ("seconds", "answer", "slow", "problem"),
    [
        pytest.param(0.5, None, set(), "", id="within"),
        pytest.param(1.0, None, {"p0"}, "against its own profile's 0.42s", id="slower"),
        pytest.param(
            0.5, {"usage": {}}, {"p0", "d0"}, "requires exact usage.prompt_tokens", id="no-usage"
        ),
    ],
)
@pytest.mark.anyio
async def test_pace_compares_each_engine_with_its_own_profile(
    load_fleet, fleet, save_profiles, profile, timed, seconds, answer, slow, problem
):
    cfg = load_fleet(fleet)
    store = save_profiles(cfg, profile("p0"), profile("d0", ttft_c=10.0))
    transport = timed({"p0": seconds, "d0": 1.0}, answer)
    rep = Report()

    found = await gate_pace(cfg, {"p0", "d0"}, rep, store, transport=transport)

    assert found == slow
    assert {line.split()[0] for line in rep.failed} == slow
    assert all(problem in line for line in rep.failed)


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        pytest.param(500, "p0 pace probe: 500", id="status"),
        pytest.param(httpx.ConnectError("refused"), "p0 pace probe: ConnectError", id="transport"),
    ],
)
@pytest.mark.anyio
async def test_pace_fails_an_engine_whose_probe_fails(
    load_fleet, fleet, transport, answer, problem
):
    cfg = load_fleet(fleet)
    rep = Report()

    slow = await gate_pace(cfg, {"p0"}, rep, transport=transport({"p0/v1/completions": answer}))

    assert slow == {"p0"}
    assert rep.failed == [problem]
    assert rep.skipped == ["d0 pace: unreachable"]


@pytest.mark.parametrize(
    ("tokenize", "live", "outcome"),
    [
        pytest.param(False, {"p0"}, "tokenize: engine.tokenize is disabled", id="disabled"),
        pytest.param(True, set(), "p0 tokenize: unreachable", id="unreachable"),
        pytest.param(True, {"p0"}, "p0 /tokenize exact count failed", id="refused"),
    ],
)
@pytest.mark.anyio
async def test_tokenize_requires_an_exact_count_from_each_live_engine(
    load_fleet, fleet, closed_url, engine_client, tokenize, live, outcome
):
    cfg = load_fleet(fleet, {"engine.tokenize": tokenize, "engines.0.url": closed_url})
    rep = Report()

    await gate_tokenize(cfg, live, engine_client, rep)

    assert outcome in (rep.failed + rep.skipped)[0]


@pytest.mark.parametrize(
    ("release", "risk"),
    [
        pytest.param(True, None, id="released"),
        pytest.param(False, "p0, p1 share a host with a KV consumer without", id="unreleased"),
    ],
)
@pytest.mark.anyio
async def test_engines_sharing_a_host_need_attested_peer_release(
    load_fleet, three_engines, contract, change, transport, release, risk
):
    p1 = {"iid": "p1", "url": "http://p0:8001", "attestation_url": SIDECAR.format("p1")}
    sidecar = {"engines.0.attestation_url": SIDECAR.format("p0")}
    document = change(three_engines, {"engine_contract": contract, "engines.1": p1} | sidecar)
    released = {"launch": {"peer_release": release}}
    sidecars = transport({"sidecar/p0": released, "sidecar/p1": released})

    found = await colocated_restart_risk(load_fleet(document), sidecars)

    assert (found == "") == (risk is None)
    assert risk is None or found.startswith(f"engines {risk}")
