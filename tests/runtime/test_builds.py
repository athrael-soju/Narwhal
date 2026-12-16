"""Tests for accepting, promoting and withdrawing engine builds, and joining engines of a build."""

from __future__ import annotations

import dataclasses

import pytest

from narwhal.config import EngineSpec
from narwhal.profiling.calibration import CalibrationCheck
from narwhal.profiling.membership import EngineSetEvidence
from narwhal.runtime.lifecycle import join
from narwhal.runtime.lifecycle.builds import accept_build, promote_build, withdraw_build
from narwhal.runtime.lifecycle.join import join_engine, join_pair
from narwhal.runtime.lifecycle.readmission import _Readmission
from narwhal.runtime.lifecycle.records import LifecycleError
from narwhal.types import Role

pytestmark = pytest.mark.anyio


def spec(iid: str, role: Role) -> EngineSpec:
    """Engine entry of a joining engine with an attestation sidecar."""
    return EngineSpec(
        iid, f"http://{iid}:8000", role, attestation_url=f"http://{iid}:8010/v1/attestation"
    )


@pytest.fixture
def upgrade(contract):
    """Next build of the test contract with a newer engine version."""
    return dataclasses.replace(contract, engine_version="0.2")


@pytest.fixture
def pairing(contract_router, upgrade, write_profiles, monkeypatch):
    """Router that accepts the next build for p9, d9 and d7, and the fabric probes it runs."""
    router = contract_router
    accept_build(router, upgrade, ["p9", "d9", "d7"])
    write_profiles(["p0", "d0", "d1", "p9", "d9", "d7"])
    probes: list[tuple[str, str]] = []

    async def attested(router, spec, transport):
        router.builds.record(spec.iid, upgrade)
        return ""

    async def evidence(cfg, engines, **options):
        return EngineSetEvidence(router.profiles, CalibrationCheck("uncalibrated"), ())

    async def checked(self, client, spec, loaded=None):
        self.outcome.starts[spec.iid] = 2000.0

    async def probe(self, source, target, body):
        probes.append((source, target))
        return True

    async def healthy(url):
        return True

    async def unchanged(self):
        return None

    monkeypatch.setattr(join, "_attestation_problem", attested)
    monkeypatch.setattr(join, "check_engine_set", evidence)
    monkeypatch.setattr(_Readmission, "_attest", checked)
    monkeypatch.setattr(_Readmission, "_check_target", checked)
    monkeypatch.setattr(_Readmission, "_compare_models", lambda self, loaded: None)
    monkeypatch.setattr(_Readmission, "_handoff", probe)
    monkeypatch.setattr(_Readmission, "_identities_unchanged", unchanged)
    monkeypatch.setattr(router.engines, "healthy", healthy)
    return router, probes


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"kv_heads": 4}, "contract.kv_heads is 4"),
        ({"engine_version": ""}, "contract.engine_version is required"),
    ],
    ids=["cache-geometry", "unset"],
)
def test_accept_build_names_refused_field(contract_router, contract, change, match):
    with pytest.raises(LifecycleError, match=match):
        accept_build(contract_router, dataclasses.replace(contract, **change), ["d9"])

    assert contract_router.builds.next is None


def test_build_changes_name_engines_and_emit_actions(contract_router, contract, upgrade):
    router = contract_router
    accept_build(router, upgrade, ["d1"])
    router.builds.record("d1", upgrade)

    with pytest.raises(LifecycleError, match="p0, d0 run the current build"):
        promote_build(router)
    with pytest.raises(LifecycleError, match="d1 run the next build"):
        withdraw_build(router)
    router.builds.record("d1", contract)
    withdraw_build(router)

    events = [event for event in router.lifecycle.events if event["action"].startswith("build")]
    assert [event["action"] for event in events] == ["build_accepted", "build_withdrawn"]
    assert events[0]["engines"] == ["d1"]
    assert router.scheduler.builds is None


def test_promote_build_makes_next_build_current(contract_router, upgrade):
    router = contract_router
    accept_build(router, upgrade, list(router.membership.ids))
    for iid in router.membership.ids:
        router.builds.record(iid, upgrade)

    promote_build(router)

    assert router.cfg.engine_contract == upgrade
    assert (router.builds.current, router.builds.next) == (upgrade, None)
    assert router.lifecycle.events[-1]["action"] == "build_promoted"


async def test_pair_join_probes_pair_together(pairing):
    router, probes = pairing

    outcomes = await join_pair(router, (spec("p9", Role.PREFILL), spec("d9", Role.DECODE)))

    assert [outcome.joined for outcome in outcomes] == [True, True]
    assert router.membership.generation == 1
    assert probes == [("p9", "d9")]
    assert router.scheduler.builds == {
        "p0": "current",
        "d0": "current",
        "d1": "current",
        "p9": "next",
        "d9": "next",
    }


async def test_pair_join_refuses_unbound_engine(pairing):
    router, probes = pairing

    outcomes = await join_pair(router, (spec("p9", Role.PREFILL), spec("d8", Role.DECODE)))

    assert [outcome.refused for outcome in outcomes] == [
        "engine d8 is not bound to the next build"
    ] * 2
    assert (router.membership.generation, probes) == (0, [])


async def test_single_join_probes_peer_of_own_build(pairing):
    router, probes = pairing
    await join_pair(router, (spec("p9", Role.PREFILL), spec("d9", Role.DECODE)))
    probes.clear()

    outcome = await join_engine(router, spec("d7", Role.DECODE))

    assert outcome.joined
    assert probes
    assert {iid for pair in probes for iid in pair} <= {"p9", "d9", "d7"}
