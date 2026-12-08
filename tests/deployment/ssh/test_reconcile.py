"""Tests for the reconciliation of trial rows with the router journal and counters."""

from __future__ import annotations

import pytest

from narwhal.deployment.ssh.reconcile import counter_deltas, metric_values, reconcile

ZERO = {
    "narwhal_offered_total": 0,
    "narwhal_served_total": 0,
    "narwhal_failed_total": 0,
    "narwhal_refused_total": 0,
    "narwhal_rejected_total": 0,
    "narwhal_expired_total": 0,
    "narwhal_invalid_requests_total": 0,
    "narwhal_cancelled_total": 0,
}


def sample(at, counters, *, run="r1", state=None, errors=None, monotonic=None):
    """Router sample with the given counters and journal run."""
    text = "".join(f'{name}{{fleet="f"}} {value}\n' for name, value in counters.items())
    return {
        "at": at,
        "monotonic": float(at) if monotonic is None else monotonic,
        "state": {"journal_run": run, **(state or {})},
        "router_metrics": text,
        "errors": errors or {},
    }


def client(*ids, outcome="completed"):
    """Client rows with the given request IDs."""
    return [{"client_rid": rid, "outcome": outcome} for rid in ids]


def journal(*ids, terminal="completed", run="r1"):
    """Terminal journal rows with the given request IDs."""
    return [{"client_rid": rid, "terminal": terminal, "run": run} for rid in ids]


def kinds(result):
    """Kinds of the diagnostics in a reconciliation report."""
    return [diagnostic["kind"] for diagnostic in result["diagnostics"]]


@pytest.fixture
def samples():
    """Two samples between which two requests were offered and served."""
    after = {**ZERO, "narwhal_offered_total": 2, "narwhal_served_total": 2}
    return [sample(0, ZERO), sample(1, after)]


def test_metric_values_sum_each_counted_series_across_labels():
    text = (
        'narwhal_served_total{fleet="f"} 3\n'
        'narwhal_served_total{fleet="g"} 2\n'
        "narwhal_engine_up 1\n"
    )

    assert metric_values(text) == {"narwhal_served_total": 5.0}


def test_a_point_whose_rows_and_counters_agree_reconciles(samples):
    result = reconcile("p1", client("a", "b"), journal("a", "b"), samples, 1.0)

    assert result["diagnostics"] == []
    assert result["client"]["sent"] == 2
    assert result["journal"] == {"terminal": 2, "outcomes": {"completed": 2}, "runs": ["r1"]}
    assert result["counter_deltas_by_run"]["r1"]["narwhal_served_total"] == 2


@pytest.mark.parametrize(
    ("clients", "rows", "expected"),
    [
        (
            client("a"),
            journal("a", "b"),
            ["client_journal_count", "client_journal_ids", "completed_count"],
        ),
        (client("a", "c"), journal("a", "b"), ["client_journal_ids"]),
        (
            client("a", "b"),
            [{"terminal": "completed", "run": "r1"}] * 2,
            ["journal_client_ids_missing"],
        ),
        (client("a", "b", outcome="failed"), journal("a", "b"), ["completed_count"]),
    ],
    ids=["count", "ids", "journal-without-ids", "completed"],
)
def test_reconcile_names_a_disagreement_between_client_and_journal(
    samples, clients, rows, expected
):
    result = reconcile("p1", clients, rows, samples, 1.0)

    assert [kind for kind in kinds(result) if kind != "counter_mismatch"] == expected


def test_reconcile_names_a_counter_that_disagrees_with_the_journal(samples):
    result = reconcile("p1", client("a", "b"), journal("a", "b", terminal="failed"), samples, 1.0)

    mismatches = {d["metric"] for d in result["diagnostics"] if d["kind"] == "counter_mismatch"}
    assert mismatches == {"narwhal_served_total", "narwhal_failed_total"}


def test_reconcile_counts_a_standby_refusal_as_an_attempt_the_balancer_retried():
    refusal = {"client_rid": "a", "terminal": "refused", "standby_refusal": True, "run": "r1"}
    rows = [*journal("a"), refusal]
    after = {
        **ZERO,
        "narwhal_offered_total": 1,
        "narwhal_served_total": 1,
        "narwhal_standby_refusals_total": 1,
    }
    before = {**ZERO, "narwhal_standby_refusals_total": 0}

    result = reconcile("p1", client("a"), rows, [sample(0, before), sample(1, after)], 1.0)

    assert result["diagnostics"] == []
    assert result["journal"]["terminal"] == 1


def test_reconcile_names_a_journal_run_without_counters(samples):
    result = reconcile("p1", client("a"), journal("a", run="r2"), samples, 1.0)

    assert {"kind": "missing_run_metrics", "point": "p1", "run": "r2"} in result["diagnostics"]


def test_counter_deltas_name_a_reset_and_a_missing_counter():
    first = {"narwhal_served_total": 5, "narwhal_failed_total": 0}
    last = {"narwhal_served_total": 1, "narwhal_offered_total": 1}

    deltas, diagnostics = counter_deltas([sample(0, first), sample(1, last)])

    assert deltas == {"r1": {}}
    assert sorted((d["kind"], d["metric"]) for d in diagnostics) == [
        ("counter_missing", "narwhal_failed_total"),
        ("counter_missing", "narwhal_offered_total"),
        ("counter_reset", "narwhal_served_total"),
    ]


def test_counter_deltas_skip_a_sample_whose_journal_run_changed_while_it_was_read():
    moved = {**sample(1, {"narwhal_served_total": 9}), "journal_run_after": "r2"}

    deltas, _ = counter_deltas([sample(0, {"narwhal_served_total": 1}), moved])

    assert deltas == {"r1": {"narwhal_served_total": 0}}


def test_reconcile_names_scrape_gaps_and_errors(samples):
    after = {**ZERO, "narwhal_offered_total": 2, "narwhal_served_total": 2}
    samples.append(sample(9, after, errors={"state": "timeout"}))

    result = reconcile("p1", client("a", "b"), journal("a", "b"), samples, 1.0)

    assert kinds(result) == ["scrape_interval_gap", "scrape_error"]


def test_reconcile_records_each_pool_change_and_new_flip_in_the_role_timeline():
    old = {"at": 0, "iid": "e1", "to": "decode"}
    new = {"at": 5, "iid": "e2", "to": "prefill"}
    first = sample(0, {**ZERO, "narwhal_flips_total": 0}, state={"pools": {"p": 1}, "flips": [old]})
    second = sample(
        1, {**ZERO, "narwhal_flips_total": 1}, state={"pools": {"p": 2}, "flips": [old, new]}
    )

    result = reconcile("p1", [], [], [first, second], 1.0)

    assert result["role_timeline"] == [
        {"observed_at": 0, "router": None, "pools": {"p": 1}},
        {"observed_at": 1, "router": None, "pools": {"p": 2}},
        {"observed_at": 1, "router": None, "flip": new},
    ]
    assert "role_history_gap" not in kinds(result)


def test_reconcile_compares_each_router_of_a_pair_with_its_own_first_sample():
    old, new = ({"at": at, "iid": "e1", "to": "decode"} for at in (0, 5))
    views = [("a", {"p": 1}, []), ("b", {"p": 2}, [old])]
    before = [
        {**sample(0, ZERO, run=name, state={"pools": pools, "flips": flips}), "router": name}
        for name, pools, flips in views
    ]
    after = [
        {
            **sample(1, ZERO, run=name, state={"pools": pools, "flips": [*flips, *added]}),
            "router": name,
        }
        for (name, pools, flips), added in zip(views, ([], [new]), strict=True)
    ]

    result = reconcile("p1", [], [], [*before, *after], 1.0)

    assert result["role_timeline"] == [
        {"observed_at": 0, "router": "a", "pools": {"p": 1}},
        {"observed_at": 0, "router": "b", "pools": {"p": 2}},
        {"observed_at": 1, "router": "b", "flip": new},
    ]


def test_reconcile_names_flips_the_counter_saw_and_no_sample_showed():
    first = sample(0, {**ZERO, "narwhal_flips_total": 0})
    second = sample(1, {**ZERO, "narwhal_flips_total": 2})

    result = reconcile("p1", [], [], [first, second], 1.0)

    assert kinds(result) == ["role_history_gap"]


def test_reconcile_counts_warmup_rows_apart_from_measured_rows(samples):
    rows = [{"client_rid": "a", "outcome": "completed", "benchmark_warmup": True}, *client("b")]

    result = reconcile("p1", rows, journal("a", "b"), samples, 1.0)

    assert (result["client"]["measured_sent"], result["client"]["warmup_sent"]) == (1, 1)
    assert result["client"]["measured_outcomes"] == {"completed": 1}
