"""Tests for accepting, promoting and withdrawing engine builds, and joining engines of a build."""

from __future__ import annotations

import dataclasses
import json

import httpx
import pytest

from narwhal.config import EngineSpec
from narwhal.profiling.calibration import CalibrationCheck
from narwhal.profiling.membership import EngineSetEvidence
from narwhal.runtime.lifecycle import join
from narwhal.runtime.lifecycle.builds import accept_build, promote_build, withdraw_build
from narwhal.runtime.lifecycle.join import join_engine, join_pair
from narwhal.runtime.lifecycle.readmission import _Readmission, validate_readmission
from narwhal.runtime.lifecycle.records import LifecycleError
from narwhal.types import Role

from ..conftest import fleet_calibration

pytestmark = pytest.mark.anyio


def spec(iid: str, role: Role) -> EngineSpec:
    """Engine entry of a joining engine with an attestation sidecar."""
    return EngineSpec(
        iid, f"http://{iid}:8000", role, attestation_url=f"http://{iid}:8010/v1/attestation"
    )


class Pairing:
    """Router that accepts the next build for p9, d9 and d7, with its fake engines."""

    def __init__(self, router, upgrade) -> None:
        self.router = router
        self.contracts = dict.fromkeys(["p9", "d9", "d7"], upgrade)
        self.checks: list[tuple[str, str]] = []
        self.broken: set[tuple[str, str]] = set()

    def calibrate(self, path, *covered: str) -> None:
        """Write a calibration file whose next-build document covers the named engines."""
        cfg, upgrade = self.router.cfg, self.router.builds.next
        document = {"contract_fingerprint": cfg.engine_contract.fingerprint()}
        if covered:
            engines = [spec(iid, Role.DECODE) for iid in covered]
            starts = dict.fromkeys(covered, 2000.0)
            part = fleet_calibration(
                dataclasses.replace(cfg, engines=engines), starts, dict.fromkeys(covered, "")
            )
            document["builds"] = {upgrade.fingerprint(): part}
            part["contract_fingerprint"] = upgrade.fingerprint()
        path.write_text(json.dumps(document))
        cfg.first_token_calibration_path = path


@pytest.fixture
def pairing(contract_router, contract, upgrade, write_profiles, monkeypatch) -> Pairing:
    """Router that accepts the next build for p9, d9 and d7, and the fabric checks it runs."""
    router = contract_router
    accept_build(router, upgrade, ["p9", "d9", "d7"])
    write_profiles(["p0", "d0", "d1", "p9", "d9", "d7"])
    fake = Pairing(router, upgrade)

    async def attested(router, spec, transport):
        router.builds.record(spec.iid, fake.contracts.get(spec.iid, contract))
        return ""

    async def evidence(cfg, engines, **options):
        return EngineSetEvidence(router.profiles, CalibrationCheck("uncalibrated"), ())

    async def attest(self, client, spec, loaded):
        router.record_build(spec.iid, {"contract": fake.contracts.get(spec.iid, contract).fields()})

    async def checked(self, client, spec):
        self.outcome.starts[spec.iid] = 2000.0

    async def handoff(self, source, target, body):
        fake.checks.append((source, target))
        if (source, target) in fake.broken:
            self.outcome.fail_fabric(target, "test handoff failed")
            return False
        return True

    async def healthy(url):
        return True

    async def unchanged(self):
        return None

    monkeypatch.setattr(join, "_attestation_problem", attested)
    monkeypatch.setattr(join, "check_engine_set", evidence)
    monkeypatch.setattr(_Readmission, "_attest", attest)
    monkeypatch.setattr(_Readmission, "_check_target", checked)
    monkeypatch.setattr(_Readmission, "_compare_models", lambda self, loaded: None)
    monkeypatch.setattr(_Readmission, "_handoff", handoff)
    monkeypatch.setattr(_Readmission, "_identities_unchanged", unchanged)
    monkeypatch.setattr(router.engines, "healthy", healthy)
    return fake


def test_accept_build_names_unset_field(contract_router, contract):
    with pytest.raises(LifecycleError, match=r"contract\.engine_version is required"):
        accept_build(contract_router, dataclasses.replace(contract, engine_version=""), ["d9"])

    assert contract_router.builds.next is None


@pytest.mark.parametrize(
    ("name", "value"),
    [("standby_peer", "http://peer:8000"), ("lease", object())],
    ids=["standby-peer", "lease"],
)
def test_accept_build_refuses_router_pair(contract_router, upgrade, name, value):
    setattr(contract_router, name, value)

    with pytest.raises(LifecycleError, match=r"without a lease .* or a standby peer"):
        accept_build(contract_router, upgrade, ["d1"])

    assert contract_router.builds.next is None


def test_accept_build_refuses_whole_wave_policy(make_router, contract, upgrade):
    router = make_router(engine_contract=contract, engine_restart_policy="whole_wave")

    with pytest.raises(LifecycleError, match="whole_wave"):
        accept_build(router, upgrade, ["d1"])

    assert router.builds.next is None


def test_accept_build_keeps_running_engine_bound(contract_router, upgrade):
    router = contract_router
    accept_build(router, upgrade, ["d1"])
    router.builds.record("d1", upgrade)

    with pytest.raises(LifecycleError, match="d1 run the next build and must stay bound"):
        accept_build(router, upgrade, ["d0"])
    router.apply_membership(router.membership.left("d1"))
    accept_build(router, upgrade, ["d0"])

    assert router.builds.bound == ("d0",)


@pytest.fixture
def started(contract_router, upgrade):
    """Router that accepts the next build for d1, which runs it."""
    accept_build(contract_router, upgrade, ["d1"])
    contract_router.builds.record("d1", upgrade)
    return contract_router


def test_promote_build_names_members_on_current_build(started):
    with pytest.raises(LifecycleError, match="p0, d0 run the current build"):
        promote_build(started)


def test_withdraw_build_names_members_on_next_build(started):
    with pytest.raises(LifecycleError, match="d1 run the next build"):
        withdraw_build(started)


def test_withdraw_build_emits_accept_and_withdraw_events(contract_router, upgrade):
    router = contract_router
    accept_build(router, upgrade, ["d1"])

    withdraw_build(router)

    events = [event for event in router.lifecycle.events if event["action"].startswith("build")]
    assert [event["action"] for event in events] == ["build_accepted", "build_withdrawn"]
    assert events[0]["engines"] == ["d1"]
    assert router.scheduler.builds is None


def test_promote_build_makes_next_build_current(contract_router, upgrade, bind_members):
    router = contract_router
    bind_members(router)

    promote_build(router)

    assert router.cfg.engine_contract == upgrade
    assert (router.builds.current, router.builds.next) == (upgrade, None)
    assert router.lifecycle.events[-1]["action"] == "build_promoted"


PAIR = (spec("p9", Role.PREFILL), spec("d9", Role.DECODE))


def refuse(request: httpx.Request) -> httpx.Response:
    """Refuse a connection to an engine or a sidecar."""
    raise httpx.ConnectError("refused", request=request)


refused = httpx.MockTransport(refuse)


async def test_pair_join_checks_pair_together(pairing):
    router = pairing.router

    outcomes = await join_pair(router, PAIR)

    assert [outcome.joined for outcome in outcomes] == [True, True]
    assert router.membership.generation == 1
    assert pairing.checks == [("p9", "d9")]
    assert router.scheduler.builds == {
        "p0": "current",
        "d0": "current",
        "d1": "current",
        "p9": "next",
        "d9": "next",
    }


@pytest.mark.parametrize(
    ("second", "refusal"),
    [
        (spec("d8", Role.DECODE), "engine d8 is not bound to the next build"),
        (spec("d9", Role.PREFILL), "a pair join needs one prefill engine and one decode engine"),
    ],
    ids=["unbound", "two-prefill"],
)
async def test_pair_join_refuses_pair(pairing, second, refusal):
    router = pairing.router

    outcomes = await join_pair(router, (spec("p9", Role.PREFILL), second))

    assert [outcome.refused for outcome in outcomes] == [refusal] * 2
    assert (router.membership.generation, pairing.checks) == (0, [])


async def test_pair_join_refuses_engine_attesting_current_build(pairing, contract):
    router = pairing.router
    pairing.contracts["d9"] = contract

    outcomes = await join_pair(router, PAIR)

    assert [outcome.failures for outcome in outcomes] == [
        ["d9: d9 runs the current build, not the next one"],
        ["d9 runs the current build, not the next one"],
    ]
    assert (router.membership.generation, pairing.checks) == (0, [])


async def test_pair_join_rolls_back_on_failed_handoff(pairing):
    router = pairing.router
    pairing.broken.add(("p9", "d9"))

    outcomes = await join_pair(router, PAIR)

    assert [outcome.joined for outcome in outcomes] == [False, False]
    assert router.membership.generation == 0
    assert {"p9", "d9"}.isdisjoint(router.membership.ids)
    assert router.builds.on_next == set()


async def test_single_join_checks_peer_of_own_build(pairing):
    router = pairing.router
    await join_pair(router, PAIR)
    pairing.checks.clear()

    outcome = await join_engine(router, spec("d7", Role.DECODE))

    assert outcome.joined
    assert pairing.checks
    assert {iid for pair in pairing.checks for iid in pair} <= {"p9", "d9", "d7"}


async def test_pair_join_refuses_next_build_without_calibration(pairing, upgrade, tmp_path):
    router = pairing.router
    pairing.calibrate(tmp_path / "calibration.json")

    outcomes = await join_pair(router, PAIR)

    assert all(f"builds.{upgrade.fingerprint()}" in outcome.refused for outcome in outcomes)
    assert (router.membership.generation, pairing.checks) == (0, [])


@pytest.mark.parametrize(
    ("covered", "problem"),
    [((), "lacks builds"), (("p0", "d0"), "has no samples for d1")],
    ids=["missing", "partial"],
)
def test_promote_build_needs_calibration_of_each_member(
    pairing, upgrade, bind_members, tmp_path, covered, problem
):
    router = pairing.router
    bind_members(router)
    pairing.calibrate(tmp_path / "calibration.json", *covered)

    with pytest.raises(LifecycleError, match=problem):
        promote_build(router)

    assert router.builds.next == upgrade


async def test_readmission_of_next_build_engine_needs_its_calibration(pairing, upgrade, tmp_path):
    router = pairing.router
    path = tmp_path / "calibration.json"
    pairing.calibrate(path, "p9", "d9")
    await join_pair(router, PAIR)
    pairing.calibrate(path)
    for iid in ("d0", "d9"):
        router.scheduler.eject(iid, "liveness")

    current = await _Readmission(router, ["d0"], False, None, (), None).run()
    upgraded = await _Readmission(router, ["d9"], False, None, (), None).run()
    joined = await join_engine(router, spec("d7", Role.DECODE))

    assert current.passed
    assert f"builds.{upgrade.fingerprint()}" in upgraded.failures["d9"][0]
    assert f"builds.{upgrade.fingerprint()}" in joined.failures[0]


@pytest.mark.parametrize(
    ("engines", "wave"), [(["d0"], False), (["p0", "d0", "d1"], True)], ids=["single", "wave"]
)
async def test_readmission_needs_calibration_of_restarted_engine(
    pairing, upgrade, tmp_path, engines, wave
):
    router = pairing.router
    pairing.calibrate(tmp_path / "calibration.json", "p9", "d9")
    await join_pair(router, PAIR)
    accept_build(router, upgrade, ["p9", "d9", "d7", "d0"])
    pairing.contracts["d0"] = upgrade
    router.scheduler.eject("d0", "liveness")

    outcome = await validate_readmission(router, engines, wave=wave, transport=refused)

    assert list(outcome.failures) == ["d0"]
    assert "has no samples for d0" in outcome.failures["d0"][0]
