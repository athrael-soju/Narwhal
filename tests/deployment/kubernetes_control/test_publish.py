"""Tests for the stage conditions, counts and serving state derived from a run record."""

from __future__ import annotations

import pytest

from narwhal.deployment.kubernetes.controller.publish import progress, stage_order
from narwhal.deployment.pipeline.run_record import LEFT_FLEET
from narwhal.deployment.spec.fleet_resource.identity import STAGES

ACCESS = "stage.narwhal-inference.com/access"


def entry(stage, status="passed", instance="", started=10.0, **fields):
    """Run record entry of a stage."""
    return {
        "stage": stage,
        "instance": instance,
        "status": status,
        "reasons": [],
        "started_at": started,
        "ended_at": started + 1,
        "failure": None,
        "reused": None,
        **fields,
    }


def record(*entries):
    """Run record with the entries."""
    return {"stages": {f"{e['stage']}[{e['instance']}]": e for e in entries}}


def conditions(found):
    """Conditions of a progress by type."""
    return {c["type"]: c for c in found.conditions}


def test_stage_order_ends_at_until():
    assert stage_order(None) == STAGES
    assert stage_order("discover") == ("access", "model", "discover")


@pytest.mark.parametrize(
    ("statuses", "value", "reason"),
    [
        pytest.param(["passed"], "True", "Passed", id="passed"),
        pytest.param(["passed", "running"], "Unknown", "Running", id="running"),
        pytest.param(["invalidated", "timeout"], "False", "Timeout", id="timeout"),
        pytest.param(["interrupted", "cancelled"], "False", "Interrupted", id="interrupted"),
    ],
)
def test_a_stage_condition_reports_its_worst_instance(statuses, value, reason):
    entries = [
        entry("engine-start", s, instance=f"engine-{n}", failure={"message": "late"})
        for n, s in enumerate(statuses)
    ]

    found = conditions(progress(record(*entries), until=None, engines=2))

    stage = found["stage.narwhal-inference.com/engine-start"]
    assert (stage["status"], stage["reason"]) == (value, reason)


def test_a_failed_stage_condition_names_the_failure_and_the_reasons():
    failed = entry("access", "failed", reasons=["no attempt yet"], failure={"message": "no node"})

    found = progress(record(failed), until=None, engines=2)

    assert conditions(found)[ACCESS]["message"] == "no node; ran because: no attempt yet"
    assert (found.stage, found.settled) == ("access", False)


def test_a_stage_after_until_keeps_the_condition_of_an_earlier_pass():
    found = progress(record(entry("access"), entry("discover")), until="access", engines=2)

    message = conditions(found)["stage.narwhal-inference.com/discover"]["message"]
    assert message == "from an earlier pass; spec.until stops at access"
    assert (found.stage, found.settled) == ("access", True)


def test_a_reused_stage_names_the_run_its_evidence_came_from():
    reused = entry("access", reused={"run_id": "f" * 32})

    condition = conditions(progress(record(reused), until=None, engines=2))[ACCESS]

    assert condition["reason"] == "Reused"
    assert condition["message"].startswith(f"evidence reused from run {'f' * 32}")


def test_stage_counts_cover_every_engine_of_an_engine_stage():
    found = progress(record(entry("engine-check", instance="engine-1")), until=None, engines=3)

    assert found.stages["engine-check"]["passed"] == 1
    assert found.stages["engine-check"]["total"] == 3
    assert found.engines == "1/3"


@pytest.mark.parametrize(
    ("router", "options", "serving"),
    [
        pytest.param("passed", {}, True, id="passed"),
        pytest.param("running", {}, False, id="starting"),
        pytest.param("running", {"was_serving": True}, True, id="restarting"),
        pytest.param("passed", {"stopped": True}, False, id="stopped"),
        pytest.param("passed", {"engines_stopped_at": 20.0}, False, id="engines-stopped"),
    ],
)
def test_the_fleet_serves_once_router_start_passes(router, options, serving):
    found = progress(record(entry("router-start", router)), until=None, engines=2, **options)

    assert found.serving is serving


def test_engines_count_only_checks_since_discover_stopped_the_engines():
    checks = [
        entry("engine-check", instance="engine-1", started=5.0),
        entry("engine-check", instance="engine-2", started=30.0),
    ]

    found = progress(record(*checks), until=None, engines=2, engines_stopped_at=20.0)

    assert found.engines == "1/2"
    assert found.reached == "engine-check"


def test_a_failed_check_of_an_engine_that_left_the_fleet_does_not_count():
    left = entry("engine-check", "invalidated", instance="engine-2", invalidation=LEFT_FLEET)
    entries = [entry("engine-check", instance="engine-1"), left]

    found = progress(record(*entries), until=None, engines=1)

    assert (found.settled, found.engines, found.stages["engine-check"]["total"]) == (True, "1/1", 1)


def test_an_empty_record_reports_no_stage():
    found = progress(None, until=None, engines=2)

    assert (found.conditions, found.stage, found.engines, found.settled) == ((), "", "0/2", False)
