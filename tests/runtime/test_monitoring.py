"""Tests for the monitoring ledger, liveness sweeps, readmission and the monitoring pass."""

from __future__ import annotations

import httpx
import pytest

from narwhal.runtime import state
from narwhal.runtime.monitoring import MonitoringLedger, monitor_once, readmit, sweep_liveness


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
