"""Tests for the bounded demand window and weighted median."""

from __future__ import annotations

import math

import pytest

from narwhal.scheduling.window import DemandWindow, weighted_median


@pytest.fixture
def window(clock):
    """Demand window that retains 10 s in 1 s buckets, with 2 values in each bucket."""
    return DemandWindow(clock, retained_s=10.0, bucket_s=1.0, merge=max, max_shapes=2)


@pytest.mark.parametrize(
    ("settings", "name"),
    [
        pytest.param({"retained_s": 0.0}, "retained_s", id="retained-zero"),
        pytest.param({"retained_s": math.inf}, "retained_s", id="retained-infinite"),
        pytest.param({"bucket_s": -1.0}, "bucket_s", id="bucket-negative"),
        pytest.param({"bucket_s": math.nan}, "bucket_s", id="bucket-nan"),
        pytest.param({"max_shapes": 0}, "max_shapes", id="no-shapes"),
    ],
)
def test_window_rejects_a_bound_that_is_not_positive(clock, settings, name):
    bounds = {"retained_s": 10.0, "bucket_s": 1.0, "max_shapes": 2} | settings

    with pytest.raises(ValueError, match=name):
        DemandWindow(clock, merge=max, **bounds)


def test_add_counts_identical_observations_in_one_cohort(clock, window):
    first = window.add(7)
    clock.advance(0.5)
    second = window.add(7)

    assert second is first
    assert (first.count, first.first, first.last) == (2, 1000.0, 1000.5)
    assert window.count() == 2


def test_shapes_past_the_limit_merge_into_one_overflow_cohort_keeping_every_count(window):
    for value in (1, 2, 3, 9, 4):
        window.add(value)

    overflow = [row for row in window.rows() if row.overflow]
    assert [(row.value, row.count) for row in overflow] == [(9, 3)]
    assert window.summary() == {
        "bucket_s": 1.0,
        "retained_s": 10.0,
        "cell_limit": 33,
        "cells": 3,
        "observations": 5,
        "overflow_observations": 3,
    }


def test_add_ignores_an_observation_older_than_retention(clock, window):
    assert window.add(1, at=clock() - 12.0) is None
    assert window.count() == 0


def test_observations_leave_once_the_clock_passes_retention(clock, window):
    window.add(1)
    clock.advance(5.0)
    window.add(2)
    clock.advance(6.5)

    assert [row.value for row in window.rows()] == [2]


def test_rows_since_skips_cohorts_last_seen_before_the_cutoff(clock, window):
    window.add(1)
    clock.advance(3.0)
    window.add(2)

    assert [row.value for row in window.rows(since=1002.0)] == [2]
    assert window.count(since=999.0) == 2


def test_replace_moves_one_observation_to_another_shape(clock, window):
    row = window.add(1)
    window.add(1)

    moved = window.replace(row, 5, at=clock())

    assert (row.count, moved.value, moved.count) == (1, 5, 1)
    assert window.count() == 2


def test_replace_keeps_the_cohort_when_the_shape_is_unchanged(clock, window):
    row = window.add(1)

    assert window.replace(row, 1, at=clock()) is row
    assert row.count == 1


def test_replace_drops_a_cohort_it_empties(clock, window):
    row = window.add(1)

    window.replace(row, 2, at=clock())

    assert [(r.value, r.count) for r in window.rows()] == [(2, 1)]


def test_replace_moves_an_observation_out_of_the_overflow_cohort(clock, window):
    for value in (1, 2, 3):
        overflow = window.add(value)

    window.replace(overflow, 1, at=clock())

    assert [(r.value, r.count, r.overflow) for r in window.rows()] == [(1, 2, False), (2, 1, False)]


@pytest.mark.parametrize(
    "row",
    [None, "pruned", "foreign"],
    ids=["no-cohort", "bucket-pruned", "cohort-from-elsewhere"],
)
def test_replace_returns_none_for_a_cohort_the_window_no_longer_holds(clock, window, row):
    held = window.add(1)
    other = DemandWindow(clock, retained_s=10.0, bucket_s=1.0, merge=max).add(1)
    if row == "pruned":
        clock.advance(20.0)
    cohort = {None: None, "pruned": held, "foreign": other}[row]

    assert window.replace(cohort, 2, at=1000.0) is None


def test_evidence_counts_observations_at_or_after_a_time(clock, window):
    window.add(1)
    clock.advance(0.4)
    window.add(1)
    clock.advance(2.0)
    window.add(2)
    window.add(2)

    assert window.evidence(since=1000.2) == (3, 1000.4)


def test_evidence_skips_a_cohort_whose_last_observation_moved(clock, window):
    window.add(1)
    clock.advance(0.4)
    last = window.add(1)
    window.replace(last, 3, at=1000.4)
    window.add(1, at=1000.1)

    count, _ = window.evidence(since=1000.2)

    assert count == 1


def test_clear_discards_every_observation(window):
    window.add(1)
    window.add(9)

    window.clear()

    assert window.count() == 0


@pytest.mark.parametrize(
    ("values", "median"),
    [
        pytest.param([(1.0, 1), (3.0, 1)], 2.0, id="even-count"),
        pytest.param([(2.0, 2), (1.0, 1)], 2.0, id="odd-count-unsorted"),
        pytest.param([(5.0, 4)], 5.0, id="one-value"),
        pytest.param([(1.0, 2), (9.0, 2)], 5.0, id="split-between-cohorts"),
    ],
)
def test_weighted_median_matches_the_median_of_the_expanded_values(values, median):
    assert weighted_median(values) == median


def test_weighted_median_rejects_values_without_observations():
    with pytest.raises(ValueError, match="observations"):
        weighted_median([(1.0, 0)])


def test_count_from_inside_a_bucket(clock, window):
    window.add(1, at=clock() - 3.8)
    window.add(2, at=clock() - 3.3)
    window.add(2, at=clock() - 3.3)
    window.add(3, at=clock() - 1.5)
    window.add(4, at=clock() - 1.2)
    window.add(5, at=clock() - 1.1)

    assert window.count(clock() - 3.5) == 5
    assert window.count(clock() - 1.15) == 1
    assert window.count() == 6


@pytest.mark.parametrize("order", [(999.8, 999.2, 999.6, 999.4), (999.4, 999.8, 999.2, 999.6)])
def test_cutoff_inside_a_cohort_skips_its_earlier_observations(window, order):
    for at in order:
        window.add(1, at=at)

    assert window.count(since=999.5) == 2
    assert window.count(since=999.6) == 2
    assert [(row.count, row.first) for row in window.rows(since=999.5)] == [(2, 999.6)]
    assert window.evidence(since=999.5) == (2, 999.6)


def test_cutoff_inside_the_overflow_cohort_skips_its_earlier_observations(window):
    for value, at in ((1, 999.1), (2, 999.1), (3, 999.2), (4, 999.8)):
        window.add(value, at=at)

    assert window.count(since=999.5) == 1
    assert [(row.value, row.count, row.overflow) for row in window.rows(since=999.5)] == [
        (4, 1, True)
    ]


@pytest.mark.parametrize(("moved", "kept"), [(999.8, 2), (999.2, 1)])
def test_count_at_a_cutoff_follows_a_replaced_observation(window, moved, kept):
    row = window.add(1, at=999.2)
    window.add(1, at=999.8)

    window.replace(row, 2, at=moved)

    assert window.count(since=999.5) == 1
    assert [(r.value, r.count) for r in window.rows(since=999.5)] == [(kept, 1)]


def test_count_after_replace(clock, window):
    row = window.add(1, at=clock() - 2.5)
    window.add(1, at=clock() - 2.5)

    window.replace(row, 2, at=clock() - 2.5)
    window.replace(window.add(3, at=clock() - 2.5), 3, at=clock() - 2.5)

    assert window.count(clock() - 4.0) == 3
    assert window.count() == 3
    assert sorted((r.value, r.count) for r in window.rows()) == [(1, 1), (2, 1), (3, 1)]


def test_count_drops_buckets_past_retention(clock, window):
    window.add(1)
    clock.advance(20.0)

    assert window.count(0.0) == 0
    window.add(2)
    assert window.count(0.0) == 1


def test_count_without_a_cutoff_skips_observations_past_retention(clock, window):
    clock.advance(0.5)
    window.add(1, at=clock() - 10.3)
    window.add(2)

    assert window.count() == 1


def test_count_includes_an_observation_at_the_cutoff(clock, window):
    window.add(1, at=clock() - 5.0)

    assert window.count(clock() - 5.0) == 1


def test_count_skips_an_observation_older_than_retention(clock, window):
    window.add(1, at=clock() - 20.0)

    assert window.count(0.0) == 0


@pytest.mark.parametrize(
    ("since", "count"),
    [
        pytest.param(-math.inf, 1, id="minus-infinity"),
        pytest.param(math.nan, 0, id="nan"),
        pytest.param(math.inf, 0, id="infinity"),
        pytest.param(1e308, 0, id="far-future"),
        pytest.param(-1e308, 1, id="far-past"),
    ],
)
def test_count_from_a_cutoff_far_from_now(clock, since, count):
    # With half-second buckets, 1e308 overflows to infinity once divided by the bucket size.
    window = DemandWindow(clock, retained_s=10.0, bucket_s=0.5, merge=max)
    window.add(1)

    assert window.count(since) == count
