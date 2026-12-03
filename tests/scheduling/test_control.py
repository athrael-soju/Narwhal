"""Tests for SLO and threshold validation, the outcome window and the prefill floor."""

from __future__ import annotations

import math

import pytest

from narwhal.scheduling.control import SLO, Thresholds
from narwhal.scheduling.outcomes import OutcomeWindow


@pytest.mark.parametrize("name", ["ttft_s", "tpot_s", "router_overhead_s"])
@pytest.mark.parametrize("value", [math.nan, math.inf], ids=["nan", "inf"])
def test_slo_rejects_a_target_that_is_not_finite(name, value):
    targets = {"ttft_s": 1.0, "tpot_s": 0.1} | {name: value}

    with pytest.raises(ValueError, match=name):
        SLO(**targets)


@pytest.mark.parametrize("name", ["expand", "shrink", "cooldown_s", "dwell_s", "panic_ratio"])
def test_thresholds_reject_a_value_that_is_not_finite(name):
    with pytest.raises(ValueError, match=name):
        Thresholds(**{name: math.inf})


@pytest.mark.parametrize(
    ("bucket_s", "retained_s", "name"),
    [
        (0.0, 10.0, "outcome_bucket_s"),
        (math.nan, 10.0, "outcome_bucket_s"),
        (1.0, -1.0, "outcome_retained_s"),
        (1.0, math.inf, "outcome_retained_s"),
    ],
    ids=["bucket-zero", "bucket-nan", "retained-negative", "retained-infinite"],
)
def test_outcome_window_rejects_a_bound_that_is_not_positive(clock, bucket_s, retained_s, name):
    with pytest.raises(ValueError, match=name):
        OutcomeWindow(clock, bucket_s, retained_s)


def test_outcome_counts_include_the_whole_bucket_that_holds_the_cutoff(clock):
    outcomes = OutcomeWindow(clock, 1.0, 60.0)
    outcomes.note_outcome(True, False, at=1000.1)
    outcomes.note_outcome(False, True, at=1000.9)
    outcomes.note_outcome(True, True, at=1002.0)

    assert outcomes.outcome_counts(1000.5) == (2, 2, 3)
    assert outcomes.outcome_counts(1001.0) == (1, 1, 1)


def test_outcomes_older_than_the_retained_horizon_are_pruned_and_counted(clock):
    outcomes = OutcomeWindow(clock, 1.0, 5.0)
    outcomes.note_outcome(True, True)
    outcomes.note_outcome(True, True)
    clock.advance(10.0)
    outcomes.note_outcome(False, False)

    assert outcomes.outcome_counts(0.0) == (0, 0, 1)
    assert outcomes.outcome_summary() == {
        "bucket_s": 1.0,
        "retained_s": 5.0,
        "covered_s": 0.0,
        "buckets": 1,
        "outcomes": 1,
        "pruned_buckets": 1,
        "pruned_outcomes": 2,
    }


def test_outcome_summary_covers_at_most_the_retained_horizon(clock):
    outcomes = OutcomeWindow(clock, 1.0, 5.0)
    outcomes.note_outcome(True, True)
    clock.advance(3.0)

    assert outcomes.outcome_summary()["covered_s"] == 3.0
    clock.advance(30.0)
    assert outcomes.outcome_summary()["covered_s"] == 5.0


def test_prefill_floor_reports_a_breach_and_its_recovery(build, clock):
    events = []
    scheduler = build("PPD", min_prefill=2, on_floor_event=events.append)

    scheduler.eject("p0", "drift")
    clock.advance(4.0)
    scheduler.record_answer("p0", "health")

    assert [(e["event"], e["live_prefill"]) for e in events] == [
        ("below_floor", 1),
        ("below_floor_recovered", 2),
    ]
    assert events[0]["ejected"] == ["p0"]
    assert events[1]["duration_s"] == 4.0
    assert scheduler.floor_snapshot() == {
        "active": False,
        "live_prefill": 2,
        "since": None,
        "breaches": 1,
        "cumulative_s": 4.0,
    }


def test_prefill_floor_snapshot_counts_an_open_breach_to_now(build, clock):
    scheduler = build("PPD", min_prefill=2)
    scheduler.eject("p1", "drift")
    clock.advance(2.5)

    snapshot = scheduler.floor_snapshot()

    assert (snapshot["active"], snapshot["since"], snapshot["cumulative_s"]) == (True, 1000.0, 2.5)


def test_prefill_floor_reports_no_breach_before_the_floor_is_first_met(build):
    events = []
    scheduler = build("PDD", min_prefill=2, on_floor_event=events.append)

    scheduler.eject("d1", "drift")

    assert events == []
    assert scheduler.floor_snapshot()["breaches"] == 0
