"""Tests for engine failure verdicts, ejection, holds and readmission."""

from __future__ import annotations

import math

import pytest

from narwhal.scheduling.availability import hold_kind
from narwhal.types import FAILURE_CLASSES, Role


@pytest.fixture
def events():
    """Empty list that collects availability events."""
    return []


@pytest.fixture
def scheduler(build, events):
    """Scheduler over two prefill and two decode engines that ejects after 2 failures."""
    return build("PPDD", eject_after=2, on_availability_event=events.append)


def live(scheduler, role=None):
    """Ids of the live engines, optionally in one role."""
    return [inst.iid for inst in scheduler.live_instances(role)]


@pytest.mark.parametrize(
    ("klass", "verdict"),
    [
        ("connection", "eject"),
        ("timeout", "verify_health"),
        ("overload", "verify_health"),
        ("inference_status", "verify_inference"),
        ("kv_handoff", "verify_inference"),
        ("stream", "verify_inference"),
    ],
)
def test_a_failure_streak_at_eject_after_returns_its_class_verdict(scheduler, klass, verdict):
    assert scheduler.record_failure("d2", klass) is None
    assert scheduler.record_failure("d2", klass) == verdict


def test_a_connection_streak_ejects_the_engine(scheduler, events):
    ejected = []
    scheduler.on_eject = ejected.append

    scheduler.record_failure("p0")
    scheduler.record_failure("p0")

    assert live(scheduler) == ["p1", "d2", "d3"]
    assert ejected == ["p0"]
    assert events == [{"event": "engine_ejected", "at": 1000.0, "iid": "p0", "cause": "connection"}]
    assert scheduler.record_failure("p0") is None


def test_record_failure_rejects_an_unknown_class(scheduler):
    with pytest.raises(ValueError, match="liveness"):
        scheduler.record_failure("p0", "liveness")


def test_failures_of_an_engine_outside_the_fleet_are_ignored(scheduler):
    assert scheduler.record_failure("gone") is None
    assert scheduler.record_failure("gone") is None


@pytest.mark.parametrize(
    ("iid", "ejected"), [("gone", False), ("p0", True)], ids=["unknown", "already-ejected"]
)
def test_eject_returns_false_for_an_engine_it_cannot_eject(scheduler, iid, ejected):
    if ejected:
        scheduler.eject(iid, "drift")

    assert scheduler.eject(iid, "drift") is False


def test_a_waiting_role_switch_is_held_from_its_first_wait(scheduler, clock):
    availability = scheduler.availability
    availability.wait_for_switch("d2", Role.PREFILL, "first")
    clock.advance(2.0)

    availability.wait_for_switch("d2", Role.PREFILL, "second")

    assert scheduler.holds_snapshot()["role_switch"] == [
        {"iid": "d2", "role": "prefill", "held_s": 2.0, "error": "second"}
    ]
    availability.forget("d2")
    assert scheduler.holds_snapshot()["role_switch"] == []


def test_a_timed_quarantine_holds_an_engine_until_its_deadline(scheduler, clock, events):
    assert scheduler.quarantine("d2", 5.0) is True
    assert live(scheduler, Role.DECODE) == ["d3"]
    clock.advance(2.0)
    assert scheduler.holds_snapshot() == {
        "timed": [{"iid": "d2", "held_s": 2.0, "remaining_s": 3.0}],
        "inference": [],
        "role_switch": [],
    }

    clock.advance(3.0)

    assert live(scheduler, Role.DECODE) == ["d2", "d3"]
    assert [(e["event"], e.get("cause")) for e in events] == [
        ("engine_hold_started", None),
        ("engine_hold_ended", "expired"),
    ]
    assert events[1]["held_s"] == 5.0


def test_an_inference_hold_replaces_a_timed_quarantine(scheduler, events):
    scheduler.quarantine("d2", 5.0)

    scheduler.quarantine("d2", math.inf)

    assert scheduler.holds_snapshot()["inference"] == [{"iid": "d2", "held_s": 0.0}]
    assert [(e["event"], e["kind"]) for e in events] == [
        ("engine_hold_started", "timed"),
        ("engine_hold_ended", "timed"),
        ("engine_hold_started", "inference"),
    ]
    assert events[1]["cause"] == "superseded"


@pytest.mark.parametrize(
    ("iid", "seconds", "prepare"),
    [
        ("d2", 0.0, None),
        ("gone", 5.0, None),
        ("d2", 5.0, "eject"),
        ("d2", 5.0, "eject-peer"),
    ],
    ids=["zero-seconds", "unknown", "ejected", "sole-live-decode"],
)
def test_quarantine_refuses_an_engine_it_cannot_hold(scheduler, iid, seconds, prepare):
    if prepare == "eject":
        scheduler.eject("d2", "drift")
    elif prepare == "eject-peer":
        scheduler.availability.roles_bound = True
        scheduler.eject("d3", "drift")

    assert scheduler.quarantine(iid, seconds) is False
    assert scheduler.quarantine_list() == []


def test_an_ejection_releases_a_hold_that_leaves_a_role_uncovered(scheduler, events):
    scheduler.availability.roles_bound = True
    scheduler.quarantine("d2", 5.0)

    scheduler.eject("d3", "drift")

    assert live(scheduler, Role.DECODE) == ["d2"]
    assert events[-1]["event"] == "engine_hold_ended"
    assert events[-1]["cause"] == "uncovered"


def test_release_hold_ends_a_quarantine_with_the_given_cause(scheduler, events):
    scheduler.quarantine("d2", 5.0)

    assert scheduler.release_hold("d2", "operator") is True
    assert scheduler.release_hold("d2", "operator") is False
    assert events[-1]["cause"] == "operator"


def test_health_evidence_readmits_an_ejected_engine_and_clears_its_streaks(scheduler, events):
    scheduler.record_failure("p0", "timeout")
    scheduler.eject("p0", "liveness")

    scheduler.record_answer("p0", "health")

    assert "p0" in live(scheduler)
    assert scheduler.breaker_snapshot()["failures"]["p0"] == dict.fromkeys(FAILURE_CLASSES, 0)
    assert scheduler.breaker_snapshot()["readmissions"] == [
        {"iid": "p0", "evidence": "health", "count": 1}
    ]
    assert events[-1] == {
        "event": "engine_readmitted",
        "at": 1000.0,
        "iid": "p0",
        "evidence": "health",
    }


def test_an_inference_suspect_stays_held_until_verification(scheduler):
    scheduler.inference_suspects.add("d2")
    scheduler.quarantine("d2", math.inf)

    scheduler.record_answer("d2", "health")
    held = scheduler.quarantine_list()
    scheduler.record_answer("d2", "verification")

    assert held == ["d2"]
    assert scheduler.quarantine_list() == []
    assert scheduler.inference_suspects == set()


@pytest.mark.parametrize(
    ("evidence", "cleared"),
    [
        ("transport", {"connection", "inference_status"}),
        ("prefill", {"connection", "inference_status", "kv_handoff"}),
        ("decode", {"connection", "inference_status", "stream"}),
    ],
)
def test_leg_evidence_clears_the_streaks_it_shows_healthy(scheduler, evidence, cleared):
    for klass in ("connection", "timeout", "inference_status", "kv_handoff", "stream"):
        scheduler.record_failure("d2", klass)

    scheduler.record_answer("d2", evidence)

    streaks = scheduler.breaker_snapshot()["failures"]["d2"]
    assert {klass for klass, count in streaks.items() if count} == (
        {"connection", "timeout", "inference_status", "kv_handoff", "stream"} - cleared
    )


def test_record_answer_rejects_unknown_evidence(scheduler):
    with pytest.raises(ValueError, match="guess"):
        scheduler.record_answer("p0", "guess")


def test_a_drain_holds_an_engine_until_it_finishes(scheduler):
    scheduler.eject("p0", "drift")
    scheduler.drain("p0")
    assert scheduler.probe_due(0.0) == []

    scheduler.finish_drain("p0")

    assert "p0" in live(scheduler)
    assert scheduler.breaker_snapshot()["readmissions"] == [
        {"iid": "p0", "evidence": "lifecycle", "count": 1}
    ]


@pytest.mark.parametrize("action", ["drain", "finish_drain"])
def test_drain_rejects_an_engine_outside_the_fleet(scheduler, action):
    with pytest.raises(KeyError, match="gone"):
        getattr(scheduler, action)("gone")


def test_an_unattested_engine_leaves_placement_until_it_attests(scheduler):
    availability = scheduler.availability

    assert availability.hold_unattested("d2") is True
    assert availability.hold_unattested("d2") is False
    assert live(scheduler, Role.DECODE) == ["d3"]
    availability.attested_again("d2")
    assert live(scheduler, Role.DECODE) == ["d2", "d3"]


def test_a_role_without_live_engines_falls_back_to_unpinned_engines(build):
    scheduler = build("PDD", pinned=frozenset({"d1"}))
    scheduler.eject("p0", "drift")

    assert [i.iid for i in scheduler.role_pool(Role.PREFILL, scheduler.live_instances())] == ["d2"]
    scheduler.availability.roles_bound = True
    assert scheduler.role_pool(Role.PREFILL, scheduler.live_instances()) == []


@pytest.mark.parametrize(
    ("pinned", "covered"), [(frozenset(), True), (frozenset({"d2"}), False)], ids=["free", "pinned"]
)
def test_role_covered_without_needs_another_engine_for_each_role(build, pinned, covered):
    scheduler = build("PDD", pinned=pinned)
    scheduler.eject("p0", "drift")

    assert scheduler.role_covered_without("d1") is covered


def test_probe_due_returns_ejected_engines_once_per_interval(scheduler, clock):
    scheduler.eject("p0", "drift")
    clock.advance(10.0)

    assert scheduler.probe_due(10.0) == ["p0"]
    assert scheduler.probe_due(10.0) == []


def test_sweep_due_opens_once_per_interval(scheduler, clock):
    assert scheduler.sweep_due(5.0) is True
    assert scheduler.sweep_due(5.0) is False
    clock.advance(5.0)
    assert scheduler.sweep_due(5.0) is True


def test_forget_drops_every_record_of_an_engine(scheduler):
    scheduler.record_failure("d2", "timeout")
    scheduler.quarantine("d2", 5.0)
    scheduler.eject("d2", "drift")
    scheduler.monitor.remove("d2")

    scheduler.forget("d2")

    snapshot = scheduler.breaker_snapshot()
    assert (snapshot["ejections"], snapshot["hold_starts"], snapshot["hold_ends"]) == ([], [], [])
    assert scheduler.ejected == {}


@pytest.mark.parametrize(("until", "kind"), [(math.inf, "inference"), (5.0, "timed")])
def test_hold_kind_names_an_infinite_hold_inference(until, kind):
    assert hold_kind(until) == kind
