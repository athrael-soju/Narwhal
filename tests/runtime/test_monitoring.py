"""Tests for the monitoring ledger, liveness sweeps, readmission and the monitoring pass."""

from __future__ import annotations

import asyncio

import anyio
import httpx
import pytest

from narwhal.config import EngineSpec
from narwhal.fleet.actions import wave_members
from narwhal.runtime import monitoring, state
from narwhal.runtime.lifecycle.manager import RECOVERY_RETRY_S
from narwhal.runtime.lifecycle.records import ValidationOutcome
from narwhal.runtime.monitoring import (
    MonitoringLedger,
    monitor_loop,
    monitor_once,
    readmit,
    sweep_liveness,
)
from narwhal.types import Request, Role

ROLES = {"p0": "prefill", "d0": "decode"}


@pytest.fixture
def events() -> list[dict]:
    """Journal events written by the ledger."""
    return []


@pytest.fixture
def ledger(events, clock) -> MonitoringLedger:
    """Monitoring ledger on the fake clock that journals to the events list."""
    return MonitoringLedger(clock, on_event=events.append)


def failed_pass(ledger: MonitoringLedger, stage: str, error: Exception, limit: int = 2) -> None:
    """Run a monitoring pass in which one stage fails."""
    with ledger.stage(stage):
        raise error
    ledger.finish_pass(limit)


def test_a_failed_stage_is_counted_and_journaled(ledger, events, clock):
    failed_pass(ledger, "health", OSError("disk"))

    stage = ledger.snapshot()["stages"]["health"]
    assert stage == {"failures": 1, "consecutive": 1, "last_class": "OSError", "last_at": clock.now}
    assert events[0] == {
        "event": "monitoring_stage_failure",
        "at": clock.now,
        "stage": "health",
        "class": "OSError",
        "consecutive": 1,
    }


def test_consecutive_failed_passes_degrade_monitoring_naming_the_first_failure(events, clock):
    degraded = []
    ledger = MonitoringLedger(clock, on_event=events.append, on_degraded=lambda: degraded.append(1))

    failed_pass(ledger, "health", OSError("disk"))
    assert not ledger.degraded
    failed_pass(ledger, "handoff", ValueError("bad"))

    assert ledger.degraded == "OSError:health"
    assert ledger.snapshot()["reason"] == "OSError:health"
    assert degraded == [1]
    assert events[-1]["event"] == "monitoring_degraded"


def test_a_clean_pass_recovers_degraded_monitoring(ledger, events):
    failed_pass(ledger, "health", OSError("disk"), limit=1)

    with ledger.stage("health"):
        pass
    ledger.finish_pass(1)

    snapshot = ledger.snapshot()
    assert (snapshot["degraded"], snapshot["core_consecutive"], snapshot["core_failures"]) == (
        False,
        0,
        1,
    )
    assert snapshot["stages"]["health"]["consecutive"] == 0
    assert events[-1]["event"] == "monitoring_recovered"


def test_a_journal_that_fails_to_write_does_not_stop_the_ledger(clock):
    def broken(row):
        raise OSError("journal full")

    ledger = MonitoringLedger(clock, on_event=broken)

    failed_pass(ledger, "health", OSError("disk"), limit=1)

    assert ledger.degraded == "OSError:health"


def test_event_loop_lag_keeps_its_high_water_mark(ledger):
    ledger.observe_event_loop_lag(0.3)
    ledger.observe_event_loop_lag(-1.0)
    ledger.observe_event_loop_busy(2.5)

    snapshot = ledger.snapshot()
    assert (snapshot["event_loop_lag_s"], snapshot["event_loop_lag_high_water_s"]) == (0.0, 0.3)
    assert snapshot["event_loop_busy_s"] == 2.5


class Engines:
    """Fake engines that answer health unless marked silent."""

    def __init__(self) -> None:
        self.silent: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer a health request, or refuse the connection of a silent engine."""
        if request.url.host in self.silent:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={})


@pytest.fixture
def engines() -> Engines:
    """Fake engines that all answer."""
    return Engines()


@pytest.fixture
def probed_router(make_router, write_profiles, engines, clock):
    """Router with profiles whose engine calls reach the fake engines."""
    write_profiles(["p0", "d0", "d1"])
    return make_router(httpx.MockTransport(engines), clock=clock)


@pytest.mark.anyio
async def test_liveness_ejects_an_engine_silent_for_the_configured_sweeps(probed_router, engines):
    engines.silent.add("d1")

    assert await sweep_liveness(probed_router) == []
    assert await sweep_liveness(probed_router) == ["d1"]

    assert set(probed_router.scheduler.ejected) == {"d1"}


@pytest.mark.anyio
async def test_liveness_without_ejection_keeps_a_silent_engine(probed_router, engines):
    engines.silent.add("d1")

    for _ in range(3):
        assert await sweep_liveness(probed_router, eject=False) == []

    assert not probed_router.scheduler.ejected


@pytest.mark.anyio
async def test_readmit_returns_an_ejected_engine_that_answers_health(probed_router, engines):
    probed_router.scheduler.eject("d1", "liveness")

    assert await readmit(probed_router, 0.0) == ["d1"]

    assert not probed_router.scheduler.ejected


@pytest.mark.anyio
async def test_readmit_keeps_a_silent_engine_out(probed_router, engines):
    probed_router.scheduler.eject("d1", "liveness")
    engines.silent.add("d1")

    assert await readmit(probed_router, 0.0) == []
    assert "d1" in probed_router.scheduler.ejected


@pytest.mark.anyio
async def test_readmit_does_nothing_on_a_standby(probed_router):
    probed_router.scheduler.eject("d1", "liveness")
    probed_router.standby = True

    assert await readmit(probed_router, 0.0) == []


@pytest.mark.anyio
async def test_a_monitoring_pass_publishes_the_handoff_with_no_failed_stage(probed_router):
    await monitor_once(probed_router)

    snapshot = probed_router.monitoring.snapshot()
    assert not any(stage["failures"] for stage in snapshot["stages"].values())
    assert state.load(probed_router.cfg.state_path)["engines"] == ["d0", "d1", "p0"]


@pytest.fixture
def validations(monkeypatch) -> list[list[str]]:
    """Failures that each readmission validation reports for p0, one list for each attempt."""
    outcomes: list[list[str]] = []

    async def validate(router, engines, **options):
        outcome = ValidationOutcome(starts=dict.fromkeys(engines, 2000.0))
        for failure in outcomes.pop(0):
            outcome.fail("p0", failure)
        return outcome

    monkeypatch.setattr(monitoring, "validate_readmission", validate)
    return outcomes


@pytest.fixture
def attested_router(make_router, write_profiles, engines, contract, clock):
    """Router with an engine contract whose engine calls reach the fake engines."""
    write_profiles(["p0", "d0", "d1"])
    return make_router(httpx.MockTransport(engines), clock=clock, engine_contract=contract)


@pytest.mark.anyio
async def test_a_failed_whole_fleet_recovery_is_tried_again(attested_router, validations, clock):
    router = attested_router
    validations += [["handoff failed"], [], []]
    for iid in router.membership.ids:
        router.scheduler.eject(iid, "liveness")

    assert await readmit(router, 0.0) == []
    assert router.lifecycle_blocked == ""
    assert await readmit(router, 0.0) == []
    assert len(validations) == 2
    clock.advance(RECOVERY_RETRY_S[0])

    assert set(await readmit(router, 0.0)) == {"d0", "d1"}
    clock.advance(RECOVERY_RETRY_S[1])
    assert await readmit(router, 0.0) == ["p0"]
    assert (router.lifecycle.wave_id, router.lifecycle.failed_wave) == ("", set())
    assert len(router.scheduler.live_instances()) == 3


@pytest.mark.parametrize("failed_before", [False, True], ids=["first", "after-a-failure"])
@pytest.mark.anyio
async def test_healthy_engines_return_while_another_engine_is_down(
    attested_router, validations, engines, clock, failed_before
):
    router = attested_router
    for iid in router.membership.ids:
        router.scheduler.eject(iid, "liveness")
    if failed_before:
        validations += [["handoff failed"]]
        assert await readmit(router, 0.0) == []
        clock.advance(RECOVERY_RETRY_S[0])
    validations += [[]]
    engines.silent.add("p0")

    assert set(await readmit(router, 0.0)) == {"d0", "d1"}

    assert (router.lifecycle_blocked, router.lifecycle.wave_id) == ("", "")
    assert {inst.iid for inst in router.scheduler.live_instances()} == {"d0", "d1"}
    assert not any(record.wave_id for record in router.lifecycle.records.values())


@pytest.mark.anyio
async def test_one_healthy_engine_waits_for_a_second_one(attested_router, validations, engines):
    router = attested_router
    for iid in router.membership.ids:
        router.scheduler.eject(iid, "liveness")
    engines.silent.update({"p0", "d0"})

    assert await readmit(router, 0.0) == []
    assert not router.lifecycle.records


@pytest.mark.parametrize(
    ("pinned", "back", "roles"),
    [
        ((), {"d0", "d1"}, {"prefill", "decode"}),
        (("d0",), {"d0", "d1"}, {"prefill", "decode"}),
        (("d0", "d1"), set(), {"decode"}),
    ],
    ids=["unpinned", "one-pinned", "all-pinned"],
)
@pytest.mark.anyio
async def test_a_recovering_sglang_engine_takes_the_role_of_the_engine_that_is_down(
    make_router, write_profiles, validations, engines, contract, pinned, back, roles
):
    write_profiles(["p0", "d0", "d1"])
    router = make_router(
        httpx.MockTransport(engines),
        backend="sglang",
        connector="mooncake",
        engine_contract=contract,
    )
    router.scheduler.pinned = frozenset(pinned)
    validations += [[]]
    for iid in router.membership.ids:
        router.scheduler.eject(iid, "liveness")
    engines.silent.add("p0")

    assert set(await readmit(router, 0.0)) == back

    instances = router.monitor.instances
    assert {instances[iid].role.value for iid in ("d0", "d1")} == roles
    assert all(instances[iid].role is Role.DECODE for iid in pinned)


@pytest.mark.anyio
async def test_a_retry_includes_a_failed_engine_that_alone_has_its_role(
    make_router, write_profiles, validations, engines, contract, clock
):
    write_profiles(["p0", "d0", "d1"])
    router = make_router(
        httpx.MockTransport(engines),
        clock=clock,
        backend="sglang",
        connector="mooncake",
        engine_contract=contract,
    )
    router.scheduler.pinned = frozenset(router.membership.ids)
    validations += [["handoff failed"], []]
    for iid in router.membership.ids:
        router.scheduler.eject(iid, "liveness")
    assert await readmit(router, 0.0) == []
    clock.advance(RECOVERY_RETRY_S[0])

    assert set(await readmit(router, 0.0)) == {"p0", "d0", "d1"}


@pytest.mark.anyio
async def test_an_operator_can_readmit_the_fleet_after_a_failed_recovery(
    attested_router, validations
):
    router = attested_router
    validations += [["handoff failed"]]
    engines = list(router.membership.ids)
    for iid in engines:
        router.scheduler.eject(iid, "liveness")
    assert await readmit(router, 0.0) == []

    members = wave_members(router.lifecycle.document())
    router.lifecycle.check_readmission(members, wave=True)
    router.lifecycle.mark_validating(members)
    router.lifecycle.readmitted(members, ValidationOutcome(starts=dict.fromkeys(members, 2000.0)))

    assert members == sorted(engines)
    assert (router.lifecycle.wave_id, len(router.scheduler.live_instances())) == ("", 3)


@pytest.mark.parametrize(
    ("starts", "state"),
    [pytest.param(1500.0, "drained", id="known"), pytest.param(None, "blocked", id="unreadable")],
)
@pytest.mark.anyio
async def test_a_wave_drain_after_a_failed_recovery_holds_the_fleet(
    attested_router, validations, starts, state
):
    router = attested_router
    validations += [["handoff failed"]]
    engines = list(router.membership.ids)
    for iid in engines:
        router.scheduler.eject(iid, "liveness")
    assert await readmit(router, 0.0) == []

    assert router.lifecycle.begin(engines, wave=True, deadline_s=30.0)
    for iid in engines:
        router.lifecycle.record_old_identity(iid, starts)
    router.lifecycle.refresh()

    assert router.lifecycle_blocked.startswith("whole-wave drain")
    assert {router.lifecycle.records[iid].state for iid in engines} == {state}
    assert not any(router.lifecycle.recovery_held(iid) for iid in engines)


@pytest.mark.anyio
async def test_a_recovery_that_cannot_start_keeps_its_retry_due(
    attested_router, validations, clock
):
    router = attested_router
    validations += [["handoff failed"], []]
    router.scheduler.eject("p0", "liveness")
    assert await readmit(router, 0.0) == []
    for iid in ("d0", "d1"):
        router.scheduler.availability.hold_unattested(iid)
    clock.advance(RECOVERY_RETRY_S[0])
    assert await readmit(router, 0.0) == []
    for iid in ("d0", "d1"):
        router.scheduler.availability.attested_again(iid)

    assert await readmit(router, 0.0) == ["p0"]


@pytest.mark.anyio
async def test_a_whole_fleet_recovery_includes_an_engine_that_failed_recovery_alone(
    attested_router, validations, clock
):
    router = attested_router
    validations += [["handoff failed"], []]
    router.scheduler.eject("p0", "liveness")
    assert await readmit(router, 0.0) == []
    for iid in ("d0", "d1"):
        router.scheduler.eject(iid, "liveness")

    assert set(await readmit(router, 0.0)) == {"p0", "d0", "d1"}


@pytest.mark.anyio
async def test_the_monitoring_loop_waits_while_decode_stays_below_its_minimum(
    make_router, write_profiles, engines
):
    write_profiles(["p0", "d0"])
    specs = [EngineSpec(iid, f"http://{iid}:8000", Role(role)) for iid, role in ROLES.items()]
    router = make_router(httpx.MockTransport(engines), engines=specs, monitor_interval_s=60.0)
    decisions = []

    def record(event):
        decisions.append(event)
        if len(decisions) > 100:
            raise asyncio.CancelledError

    router.scheduler.on_control_event = record
    router.scheduler.eject("d0", "liveness")
    assert router.controller.note_prefill_risk(Request("r0", input_len=20_000))
    router.control_wakeup.set()
    loop = asyncio.create_task(monitor_loop(router))
    await anyio.wait_all_tasks_blocked()

    assert not loop.done()
    assert [event["result"] for event in decisions] == ["blocked"]
    assert router.controller.prefill_risk_pending
    loop.cancel()
