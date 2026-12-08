"""Tests for decode drift windows and health verdicts."""

from __future__ import annotations

import pytest

from narwhal.scheduling.health import DriftTracker


@pytest.fixture
def tracker(clock):
    """Drift tracker with 10 s windows: probation after 2, eviction after 3, recovery after 2."""
    return DriftTracker(
        clock=clock,
        window_s=10.0,
        band=2.0,
        min_samples=2,
        probation_windows=2,
        evict_windows=3,
        recovery_windows=2,
        penalty_s=0.5,
    )


@pytest.fixture
def run(tracker, clock):
    """Close drift windows with the given residual for each engine."""

    def close(residuals: dict[str, float], windows: int = 1) -> list[tuple[str, str]]:
        verdicts = []
        for _ in range(windows):
            for iid, residual in residuals.items():
                for _ in range(tracker.min_samples):
                    tracker.note(iid, residual)
            clock.advance(tracker.window_s)
            verdicts += tracker.tick()
        return verdicts

    return close


def test_sustained_drift_moves_an_engine_through_probation_to_eviction(tracker, run):
    run({"e0": 1.0})

    assert run({"e0": 3.0}, windows=2) == [("probation", "e0")]
    assert tracker.probation_set() == {"e0"}
    assert run({"e0": 3.0}) == [("evict", "e0")]
    assert tracker.probation_set() == {"e0"}


def test_healthy_windows_end_probation(tracker, run):
    run({"e0": 1.0})
    run({"e0": 3.0}, windows=2)

    assert run({"e0": 1.0}, windows=2) == [("recover", "e0")]
    assert tracker.probation_set() == set()


def test_a_healthy_window_restarts_the_drift_count(run):
    run({"e0": 1.0})
    run({"e0": 3.0})
    run({"e0": 1.0})

    assert run({"e0": 3.0}) == []


def test_a_window_closes_only_after_window_s(tracker, clock):
    tracker.note("e0", 1.0)
    tracker.note("e0", 1.0)
    clock.advance(9.0)

    assert tracker.tick() == []
    assert tracker.score("e0") is None
    clock.advance(1.0)
    tracker.tick()
    assert tracker.score("e0") == 1.0


def test_a_window_with_too_few_samples_closes_undersampled(tracker, clock):
    tracker.note("e0", 5.0)
    clock.advance(10.0)
    tracker.tick()
    clock.advance(10.0)
    tracker.tick()

    assert tracker.score("e0") is None
    assert tracker.window_stats()["e0"] == {
        "scored": 0,
        "undersampled": 1,
        "last_scored_s_ago": None,
        "prefill_paused": False,
        "prefill_pauses": 0,
    }


def test_window_stats_report_the_age_of_the_last_scored_window(tracker, run, clock):
    run({"e0": 1.0})
    clock.advance(4.0)

    stats = tracker.window_stats()["e0"]

    assert (stats["scored"], stats["last_scored_s_ago"]) == (1, 4.0)


def test_the_baseline_band_widens_with_a_slower_healthy_engine(run):
    run({"e0": 1.8})

    assert run({"e0": 3.0}, windows=2) == []


def test_fleet_wide_drift_withholds_every_verdict(run):
    run({"a": 1.0, "b": 1.0, "c": 1.0})

    assert run({"a": 3.0, "b": 3.0, "c": 3.0}, windows=4) == []


def test_an_outlier_keeps_its_verdict_through_a_fleet_wide_surge(run):
    run({"a": 1.0, "b": 1.0, "c": 1.0})

    assert run({"a": 10.0, "b": 3.0, "c": 3.0}, windows=2) == [("probation", "a")]


def test_a_relative_band_of_zero_disables_the_surge_veto(clock, run, tracker):
    tracker.relative_band = 0.0
    run({"a": 1.0, "b": 1.0, "c": 1.0})

    verdicts = run({"a": 3.0, "b": 3.0, "c": 3.0}, windows=2)

    assert sorted(verdicts) == [("probation", "a"), ("probation", "b"), ("probation", "c")]


def test_a_new_engine_takes_its_baseline_from_its_peers(run):
    run({"a": 1.0, "b": 1.0})

    assert run({"a": 1.0, "b": 1.0, "new": 3.0}, windows=2) == [("probation", "new")]


def test_a_prefill_pause_restarts_the_window_and_keeps_probation(tracker, run, clock):
    run({"e0": 1.0})
    run({"e0": 3.0}, windows=2)
    tracker.note("e0", 3.0)

    tracker.pause_for_prefill("e0")
    tracker.pause_for_prefill("e0")

    stats = tracker.window_stats()["e0"]
    assert (stats["prefill_paused"], stats["prefill_pauses"]) == (True, 1)
    assert tracker.probation_set() == {"e0"}
    clock.advance(5.0)
    tracker.note("e0", 3.0)
    tracker.note("e0", 3.0)
    clock.advance(5.0)
    assert tracker.tick() == []
    assert tracker.window_stats()["e0"]["prefill_paused"] is False


def test_evicted_drops_an_engines_history(tracker, run):
    run({"e0": 1.0})
    run({"e0": 3.0}, windows=2)

    tracker.evicted("e0")

    assert (tracker.probation_set(), tracker.score("e0"), tracker.window_stats()) == (
        set(),
        None,
        {},
    )


@pytest.mark.parametrize(
    ("residuals", "ejected"),
    [
        pytest.param({"e0": 4.0, "e1": 4.0, "e2": 4.0, "e3": 4.0}, set(), id="fleet-wide"),
        pytest.param({"e0": 4.0, "e1": 1.0, "e2": 1.0, "e3": 1.0}, {"e0"}, id="one-engine"),
    ],
)
def test_engines_with_staggered_windows_are_compared(tracker, clock, residuals, ejected):
    verdicts = []
    for second in range(80):
        for n, iid in enumerate(residuals):
            if second >= n:
                tracker.note(iid, residuals[iid] if second >= 20 else 1.0)
        clock.advance(1.0)
        verdicts += tracker.tick()

    assert {iid for verdict, iid in verdicts if verdict == "evict"} == ejected


def test_the_scores_of_ejected_engines_do_not_excuse_a_slow_engine(tracker, run, clock):
    run(dict.fromkeys(("e0", "e1", "e2"), 1.0))
    assert run(dict.fromkeys(("e0", "e1", "e2"), 4.0)) == []

    verdicts = []
    for _ in range(2):
        tracker.note("e0", 4.0)
        tracker.note("e0", 4.0)
        clock.advance(tracker.window_s)
        verdicts += tracker.tick({"e1", "e2"})

    assert verdicts == [("probation", "e0")]
