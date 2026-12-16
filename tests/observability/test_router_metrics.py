"""Tests for the router metrics rendered from a state snapshot."""

from __future__ import annotations

from collections import Counter

import pytest

from narwhal.contracts import METRICS, current
from narwhal.observability.metrics.families import slo_histogram, slo_label, values
from narwhal.observability.metrics.render import render
from narwhal.observability.metrics.traffic import AdoptedCounts
from narwhal.scheduling.availability import EJECTION_CAUSES, READMISSION_EVIDENCE


@pytest.fixture
def scrape(router_state):
    """Runner that renders a router state and returns the samples of its families."""

    def run(state=None, **options):
        families = render(state or router_state, **options)
        return [sample for family in families for sample in family.samples]

    return run


def test_render_yields_each_family_once_under_the_metrics_contract(router_state, scrape):
    names = [family.name for family in render(router_state)]

    assert len(names) == len(set(names))
    labels = {"contract": "metrics", "version": str(current(METRICS))}
    assert values(scrape(), "narwhal_contract_info", labels) == [1]


@pytest.mark.parametrize(
    ("ha", "role", "ready", "epoch"),
    [({}, "active", 1, 0), ({"role": "standby", "ready": False, "epoch": 7}, "standby", 0, 7)],
    ids=["no-lease", "standby"],
)
def test_the_router_lease_gauges_follow_the_ha_state(router_state, scrape, ha, role, ready, epoch):
    router_state["ha"] = ha

    samples = scrape(router_state)

    assert values(samples, "narwhal_router_role", {"role": role}) == [1]
    assert sum(values(samples, "narwhal_router_role")) == 1
    assert values(samples, "narwhal_router_ready") == [ready]
    assert values(samples, "narwhal_router_lease_epoch") == [epoch]


def test_decode_engines_report_the_prefill_role_while_the_prefill_pool_is_empty(
    router_state, scrape
):
    router_state["pools"] = {"prefill": [], "decode": ["d0"]}

    samples = scrape(router_state)

    assert values(samples, "narwhal_instance_role", {"iid": "d0", "role": "decode"}) == [1]
    assert values(samples, "narwhal_instance_role", {"iid": "d0", "role": "prefill"}) == [1]
    assert values(samples, "narwhal_pool_instances", {"role": "decode"}) == [1]


def test_breaker_counters_start_at_zero_for_every_cause_of_each_member(router_state, scrape):
    router_state["breaker"] = {
        "failures": {"e0": {"connection": 2}},
        "ejections": [{"iid": "e0", "cause": EJECTION_CAUSES[0], "count": 4}],
    }

    samples = scrape(router_state)

    ejections = values(samples, "narwhal_engine_ejections_total", {"iid": "e0"})
    assert sorted(ejections) == [0] * (len(EJECTION_CAUSES) - 1) + [4]
    readmissions = values(samples, "narwhal_engine_readmissions_total", {"iid": "e0"})
    assert readmissions == [0] * len(READMISSION_EVIDENCE)
    streak = {"iid": "e0", "class": "connection"}
    assert values(samples, "narwhal_engine_breaker_streak", streak) == [2]


def test_role_change_counters_start_at_zero_for_every_caller_and_target(router_state, scrape):
    router_state["control"] = {"flips": {"reactive:decode": 3, "manual:prefill": 1}}

    samples = scrape(router_state)

    assert values(samples, "narwhal_flips_total", {"by": "reactive", "to": "decode"}) == [3]
    assert values(samples, "narwhal_flips_total", {"by": "manual", "to": "prefill"}) == [1]
    assert values(samples, "narwhal_flips_total", {"by": "decode_floor", "to": "decode"}) == [0]
    assert values(samples, "narwhal_flips_total", {"by": "opening", "to": "prefill"}) == [0]
    assert len(values(samples, "narwhal_flips_total")) == 6


DECISION_NUMBERS = ("projected_ttft_ratio", "projected_tpot_ratio", "prefill_work", "decode_work")
DECISION_NUMBERS += ("objective", "decode_tokens_per_engine", "decode_requests_per_engine")
DECISION_FAMILIES = ("proposed_engines", "last_decision", "projected_slo_ratio", "objective")
DECISION_FAMILIES += ("phase_work_engines", "decode_tokens_per_engine", "decode_model")
DECISION_FAMILIES += ("decode_requests_per_engine",)


def test_controller_decision_gauges_appear_only_after_a_decision(router_state, scrape):
    before = scrape()
    decision = dict.fromkeys(DECISION_NUMBERS, 2) | {"by": "reactive", "reason": "pressure"}
    router_state["control"] = {
        "decisions": {"reactive:applied": 3},
        "last_decision": decision | {"result": "applied", "decode_profile_covered": True},
    }

    after = scrape(router_state)

    for family in DECISION_FAMILIES:
        assert values(before, f"narwhal_controller_{family}") == []
        assert values(after, f"narwhal_controller_{family}")
    assert values(after, "narwhal_controller_decisions_total", {"result": "applied"}) == [3]
    assert values(after, "narwhal_controller_last_decision", {"reason": "pressure"}) == [1]


def test_demand_evidence_marks_the_refusing_gate_and_counts_risk_events(router_state, scrape):
    before = scrape()
    router_state["demand_evidence"] = {
        "blocked_gate": "trend",
        "trend_ratio": 1.4,
        "risk_events": {"eviction": 2, "timeout": 0},
    }
    history = {"cells": 3, "cell_limit": 9, "observations": 30, "overflow_observations": 1}
    router_state["demand_history"] = {"short": history}

    samples = scrape(router_state)

    assert values(before, "narwhal_demand_evidence_trend_ratio") == []
    assert values(before, "narwhal_demand_evidence_risk_events_total") == []
    assert values(samples, "narwhal_demand_evidence_refused", {"gate": "trend"}) == [1]
    assert sum(values(samples, "narwhal_demand_evidence_refused")) == 1
    assert values(samples, "narwhal_demand_evidence_trend_ratio") == [1.4]
    assert values(samples, "narwhal_demand_evidence_risk_events_total") == [2, 0]
    assert values(samples, "narwhal_demand_history_cells", {"window": "short"}) == [3]


def test_attainment_pruning_appears_once_evidence_has_been_pruned(router_state, scrape):
    assert values(scrape(), "narwhal_attainment_evidence_pruned_total") == []

    router_state["attainment"] = {"pruned_buckets": 1, "pruned_outcomes": 5}
    samples = scrape(router_state)

    assert values(samples, "narwhal_attainment_evidence_pruned_total", {"kind": "outcomes"}) == [5]


def test_slo_budgets_carry_their_origin_and_the_slo_label(router_state, scrape):
    router_state["slo"] = {"ttft_s": 1.5, "tpot_s": None}
    derived = {"ttft_s": 2.0, "tpot_s": 0.05, "origin": "derived"}

    configured = scrape(router_state)
    router_state["slo"] = derived

    labels = {"metric": "ttft", "slo": "1.5", "origin": "configured"}
    assert values(configured, "narwhal_slo_seconds") == [1.5]
    assert values(configured, "narwhal_slo_seconds", labels) == [1.5]
    assert values(scrape(router_state), "narwhal_slo_seconds", {"origin": "derived"}) == [2, 0.05]


def test_outcome_reasons_render_as_labeled_counters(router_state, scrape):
    router_state["outcome_reasons"] |= {
        "failed": {"engine_error": 2},
        "refused": {"ttft": 1},
        "rejected": {"capacity": 4},
    }
    router_state["admission"]["standby_refusals"] = {"capacity": 6}

    samples = scrape(router_state)

    assert values(samples, "narwhal_failed_total", {"reason": "engine_error"}) == [2]
    assert values(samples, "narwhal_refused_total", {"cause": "ttft"}) == [1]
    assert values(samples, "narwhal_rejected_total", {"reason": "capacity"}) == [4]
    assert values(samples, "narwhal_standby_refusals_total", {"reason": "capacity"}) == [6]


def test_engine_rows_render_by_engine_and_phase(router_state, scrape):
    router_state |= {
        "resident": {"e0": {"prefill": 1, "decode": 2}},
        "seats": {"engines": {"e0": {"prefill": 4}}},
        "handoff": {"e0": {"kv_lease_s": 30.0, "bound_s": None}},
        "ejected": ["e1"],
        "holds": {"timed": [{"iid": "e1"}]},
        "breaker": {"verifying": [{"iid": "e1", "kind": "inference"}]},
        "health": {"e0": {"scored": 5, "prefill_paused": True}},
        "lifecycle": {"engines": {"e1": {"draining": True, "state": "draining"}}},
        "membership": {"generation": 3, "joins": {"admitted": 2}},
    }

    samples = scrape(router_state)

    assert values(samples, "narwhal_resident_requests", {"iid": "e0", "phase": "decode"}) == [2]
    assert values(samples, "narwhal_engine_seats", {"iid": "e0"}) == [4, 0]
    assert values(samples, "narwhal_kv_lease_seconds", {"iid": "e0"}) == [30.0]
    assert values(samples, "narwhal_handoff_bound_seconds") == []
    assert values(samples, "narwhal_ejected_instances") == [1]
    assert values(samples, "narwhal_engine_held", {"iid": "e1", "kind": "timed"}) == [1]
    assert values(samples, "narwhal_engine_breaker_verifying", {"kind": "inference"}) == [1]
    assert values(samples, "narwhal_health_prefill_paused", {"iid": "e0"}) == [1]
    assert values(samples, "narwhal_engine_draining", {"iid": "e1"}) == [1]
    assert values(samples, "narwhal_engine_lifecycle_state", {"state": "draining"}) == [1]
    assert values(samples, "narwhal_membership_generation") == [3]
    assert values(samples, "narwhal_engine_joins_total", {"outcome": "admitted"}) == [2]


def test_histograms_and_engine_requests_render_only_when_given(scrape):
    seat = slo_histogram("narwhal_seat_seconds", "Seat", 2.0)
    seat.labels(slo_label(2.0))
    queue = slo_histogram("narwhal_queue_wait_seconds", "Wait", 2.0, ("stage",))
    queue.labels("decode", slo_label(2.0)).observe(0.2)

    without = scrape()
    given = scrape(histograms=[seat, queue], requests={"e0": 9})

    for name in ("narwhal_seat_seconds_count", "narwhal_engine_requests_total"):
        assert values(without, name) == []
    assert values(given, "narwhal_seat_seconds_count", {"slo": "2"}) == [0]
    assert values(given, "narwhal_queue_wait_seconds_count", {"stage": "decode"}) == [1]
    assert values(given, "narwhal_engine_requests_total", {"iid": "e0"}) == [9]


def test_an_slo_histogram_scales_its_edges_and_exports_no_created_series():
    histogram = slo_histogram("narwhal_ttft_seconds", "First token", 2.0)
    histogram.labels(slo_label(2.0)).observe(0.3)

    samples = histogram.collect()[0].samples

    edges = [s.labels["le"] for s in samples if s.name == "narwhal_ttft_seconds_bucket"]
    assert edges[:4] == ["0.05", "0.1", "0.2", "0.4"]
    assert edges[4:] == ["0.7", "1.0", "1.4", "2.0", "3.0", "6.0", "20.0", "+Inf"]
    assert values(samples, "narwhal_ttft_seconds_bucket", {"le": "0.2"}) == [0]
    assert values(samples, "narwhal_ttft_seconds_bucket", {"le": "0.4"}) == [1]
    assert values(samples, "narwhal_ttft_seconds_sum") == [0.3]
    assert not [s.name for s in samples if s.name.endswith("_created")]


def adopted_counts() -> AdoptedCounts:
    """Adopted counts of four offered requests, one rejection and two engine errors."""
    adopted = AdoptedCounts(exported={"failed": ("engine_error",)})
    adopted.add(
        {"offered": 1, "rejected": 0},
        {"offered": 5, "rejected": 1},
        {"failed": Counter({"timeout": 1})},
        {"failed": Counter({"timeout": 1, "engine_error": 2})},
    )
    adopted.risk_events["eviction"] += 1
    return adopted


def test_adopted_handoff_counts_leave_the_process_counters(router_state, scrape):
    router_state |= {
        "offered": 7,
        "served": 3,
        "demand_evidence": {"risk_events": {"eviction": 3}},
    }
    router_state["outcome_reasons"]["failed"] = {"engine_error": 2, "timeout": 1}

    samples = scrape(router_state, adopted=adopted_counts())

    assert values(samples, "narwhal_offered_total") == [3]
    assert values(samples, "narwhal_served_total") == [3]
    assert values(samples, "narwhal_failed_total", {"reason": "engine_error"}) == [0]
    assert values(samples, "narwhal_failed_total", {"reason": "timeout"}) == [1]
    assert values(samples, "narwhal_demand_evidence_risk_events_total") == [2]


def test_an_adopted_reason_left_at_zero_disappears_unless_it_is_exported(router_state):
    router_state["outcome_reasons"]["failed"] = {"engine_error": 2, "carried": 1}
    adopted = adopted_counts()
    adopted.reasons["failed"]["carried"] += 1

    local = adopted.local(router_state)

    assert local["outcome_reasons"]["failed"] == {"engine_error": 0}
    assert router_state["outcome_reasons"]["failed"]["carried"] == 1
