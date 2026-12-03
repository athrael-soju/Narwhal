"""Tests for the plan of a run, which decides the stages and writes nothing."""

from __future__ import annotations

import pytest

from narwhal.deployment.pipeline import run_record
from narwhal.deployment.pipeline.runner.contract import (
    Input,
    Refreshed,
    StaticTopology,
    Unobserved,
)

ALL = ("fetch", "start[h1]", "start[h2]", "check[h1]", "check[h2]", "report")


def ran(result):
    """Reasons of each decision to run, by stage key."""
    return {decision.key: decision.reasons for decision in result.decisions if decision.ran}


def test_plan_of_a_new_directory_runs_every_stage_and_creates_nothing(make_runner, inputs, run_dir):
    result = make_runner().plan(inputs)

    assert ran(result) == dict.fromkeys(ALL, ("no attempt yet",))
    assert not run_dir.exists()


def test_plan_after_a_run_holds_every_stage_and_writes_nothing(make_runner, fleet, inputs, run_dir):
    runner = make_runner()
    runner.run(inputs)
    before = (run_dir / run_record.RECORD).read_bytes()
    fleet.calls.clear()

    result = runner.plan(inputs)

    assert ran(result) == {}
    assert fleet.calls == []
    assert (run_dir / run_record.RECORD).read_bytes() == before


def test_plan_names_the_product_a_later_stage_waits_for(make_runner, inputs):
    runner = make_runner()
    runner.run(inputs)

    result = runner.plan({**inputs, "config": Input.value({"model": "n"}, "fleet.yaml")})

    assert ran(result) == {
        "fetch": ("config changed",),
        "start[h1]": ("runs after fetch if plan changes",),
        "start[h2]": ("runs after fetch if plan changes",),
        "check[h1]": ("runs after start[h1] if process[h1] changes",),
        "check[h2]": ("runs after start[h2] if process[h2] changes",),
        "report": ("runs after start[h1] if process[h1] changes",),
    }


def test_plan_reruns_every_later_stage_after_a_changed_output(make_runner, inputs, run_dir):
    runner = make_runner()
    runner.run(inputs)
    (run_dir / "stages/fetch/attempt-1/fetch.txt").write_text("edited")

    reasons = ran(runner.plan(inputs))

    assert reasons["fetch"] == ("output stages/fetch/attempt-1/fetch.txt changed",)
    assert reasons["start[h1]"] == ("runs after fetch, whose output changed",)
    assert run_record.read(run_dir)["stages"]["start[h1]"]["status"] == "passed"


def test_plan_holds_a_stage_whose_process_it_cannot_observe_and_names_the_check(
    make_runner, fleet, inputs
):
    runner = make_runner()
    runner.run(inputs)
    fleet.processes["h1"] = Unobserved(fleet.processes["h1"])

    decision = next(d for d in runner.plan(inputs).decisions if d.key == "start[h1]")

    assert (decision.ran, decision.unobserved) == (False, ("process[h1]",))


def test_plan_notes_a_restarted_process_that_run_checks_first(make_runner, fleet, inputs):
    runner = make_runner()
    runner.run(inputs)
    fleet.processes["h1"] = Refreshed({"host": "h1", "generation": 2}, checked=False)

    result = runner.plan(inputs)

    assert "start[h1]" not in ran(result)
    assert any(note.startswith("process[h1] restarted") for note in result.notes)
    assert ran(result)["check[h1]"] == ("process[h1] changed",)


def test_plan_refuses_a_run_directory_of_another_target(make_runner, inputs):
    make_runner().run(inputs)

    with pytest.raises(ValueError, match="holds a ssh run"):
        make_runner(target="dev").plan(inputs)


def test_plan_stops_at_the_until_stage(make_runner, inputs):
    result = make_runner().plan(inputs, until="start")

    assert [decision.key for decision in result.decisions] == ["fetch", "start[h1]", "start[h2]"]


def test_plan_runs_a_stage_whose_instances_an_earlier_rerun_decides(make_runner, inputs):
    make_runner().run(inputs)
    unknown = make_runner(topology=StaticTopology({}))

    result = unknown.plan({**inputs, "config": Input.value({"model": "n"}, "fleet.yaml")})

    reasons = ran(result)

    assert set(reasons) == {"fetch", "start", "check", "report"}
    assert (reasons["start"], reasons["check"]) == (("runs after fetch",), ("runs after start",))


def test_plan_refuses_a_topology_without_instances_when_no_stage_reruns(make_runner, inputs):
    make_runner().run(inputs)

    with pytest.raises(ValueError, match="no instances for scope H"):
        make_runner(topology=StaticTopology({})).plan(inputs)
