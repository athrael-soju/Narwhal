"""Tests for runs of the stage graph: reruns, failures, concurrency, locks and recovery."""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from narwhal import processes
from narwhal.deployment.launch_engine.evidence import CheckFailed
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.pipeline.commands import RemoteTimeout
from narwhal.deployment.pipeline.run_record import RunLocked
from narwhal.deployment.pipeline.runner.contract import (
    Adoptable,
    Cancelled,
    Command,
    Held,
    Input,
    Interrupted,
    Outcome,
    Refreshed,
    RunCancelled,
    Spent,
    StageFailed,
    StaticTopology,
    Stop,
    Unobserved,
    stage_result,
)
from narwhal.files import replace_private

ALL = ("fetch", "start[h1]", "start[h2]", "check[h1]", "check[h2]", "report")


def ran(result):
    """Reasons of each decision to run, by stage key."""
    return {decision.key: decision.reasons for decision in result.decisions if decision.ran}


class Exited(RuntimeError):
    """Failure of a host command that carries a context."""

    def __init__(self, context):
        super().__init__("host command failed")
        self.context = context


@pytest.mark.parametrize(
    ("options", "match"),
    [
        ({"concurrency": 0}, "concurrency must be at least 1"),
        ({"target": "local"}, "target must be one of"),
        ({"actions": {"ghost": print}}, "unknown stages: ghost"),
        ({"probes": {}}, "probes must cover exactly the live facts"),
        ({"max_age": {"plan": 1.0}}, "not live: plan"),
        ({"max_age": {"process": 0.0}}, "positive number of seconds: process"),
    ],
)
def test_runner_refuses_inconsistent_options(make_runner, options, match):
    with pytest.raises(ValueError, match=match):
        make_runner(**options)


def test_run_refuses_an_unknown_until_stage(make_runner, inputs):
    with pytest.raises(ValueError, match="unknown stage nope"):
        make_runner().run(inputs, until="nope")


def test_run_refuses_a_stage_without_an_action(make_runner, fleet, inputs):
    actions = fleet.actions()
    del actions["report"]

    with pytest.raises(ValueError, match="no action for stages: report"):
        make_runner(actions=actions).run(inputs)


def test_run_refuses_inputs_that_differ_from_the_graph(make_runner, inputs):
    del inputs["tuning"]

    with pytest.raises(ValueError, match="missing tuning"):
        make_runner().run({**inputs, "extra": Input.value(1, "x")})


def test_first_run_runs_every_stage_in_graph_order(make_runner, fleet, inputs):
    result = make_runner().run(inputs)

    assert fleet.calls == list(ALL)
    assert ran(result) == dict.fromkeys(ALL, ("no attempt yet",))


def test_run_records_each_passed_attempt_with_its_outputs_products_and_processes(
    make_runner, inputs, run_dir
):
    make_runner().run(inputs)
    record = run_record.read(run_dir)
    entry = record["stages"]["start[h1]"]

    assert record["lock"] is None
    assert entry["status"] == "passed"
    assert entry["directory"] == "stages/start/h1/attempt-1"
    assert entry["products"] == {"process": {"host": "h1", "generation": 1}, "layout": "L1"}
    assert entry["processes"] == [{"name": "server", "host": "h1", "generation": 1}]
    assert [output["path"] for output in entry["outputs"]] == [
        "stages/start/h1/attempt-1/start.txt"
    ]
    assert stat.S_IMODE((run_dir / entry["directory"]).stat().st_mode) == 0o700


def test_run_keys_input_digests_under_the_run_salt(make_runner, inputs, run_dir):
    make_runner().run(inputs)
    salt = run_record.find_salt(run_dir)

    assert salt is not None
    assert run_record.read(run_dir)["inputs"]["tuning"] == {
        "digest": run_record.keyed(salt, inputs["tuning"].digest),
        "source": "flag",
    }


def test_run_makes_the_run_directory_private(make_runner, inputs, run_dir):
    make_runner().run(inputs)

    assert stat.S_IMODE(run_dir.stat().st_mode) == 0o700


def test_second_run_skips_every_stage_whose_result_holds(make_runner, fleet, inputs):
    runner = make_runner()
    runner.run(inputs)
    fleet.calls.clear()

    result = runner.run(inputs)

    assert fleet.calls == []
    assert [decision.key for decision in result.decisions] == list(ALL)
    assert ran(result) == {}


def test_run_stops_after_the_until_stage(make_runner, fleet, inputs, run_dir):
    make_runner().run(inputs, until="start")

    assert fleet.calls == ["fetch", "start[h1]", "start[h2]"]
    assert run_record.read(run_dir)["until"] == "start"


def test_a_changed_input_reruns_only_the_stages_its_rule_names(make_runner, inputs):
    runner = make_runner()
    runner.run(inputs)

    result = runner.run({**inputs, "tuning": Input.value(2, "flag")})

    assert ran(result) == {"report": ("tuning changed",)}


def test_a_rerun_that_returns_the_same_product_leaves_later_stages_alone(make_runner, inputs):
    runner = make_runner()
    runner.run(inputs)

    result = runner.run({**inputs, "config": Input.value({"model": "n"}, "fleet.yaml")})

    assert ran(result) == {"fetch": ("config changed",)}


def test_a_changed_product_reruns_every_stage_that_reads_it(make_runner, fleet, inputs):
    runner = make_runner()
    runner.run(inputs)
    fleet.plan = "v2"

    result = runner.run({**inputs, "config": Input.value({"model": "n"}, "fleet.yaml")})

    assert ran(result) == {
        "fetch": ("config changed",),
        "start[h1]": ("plan changed",),
        "start[h2]": ("plan changed",),
    }


def test_a_gone_process_reruns_its_stage_and_the_stages_that_read_its_identity(
    make_runner, fleet, inputs
):
    runner = make_runner()
    runner.run(inputs)
    del fleet.processes["h1"]
    fleet.generation = 2

    result = runner.run(inputs)

    assert ran(result) == {
        "start[h1]": ("process[h1] is gone",),
        "check[h1]": ("process[h1] changed",),
        "report": ("process[h1] changed",),
    }


@pytest.mark.parametrize(
    "current",
    [
        pytest.param(Unobserved({"host": "h1", "generation": 1}), id="unobserved"),
        pytest.param(Refreshed({"host": "h1", "generation": 1}, checked=False), id="unchecked"),
    ],
)
def test_run_reruns_a_stage_whose_process_it_cannot_confirm(make_runner, fleet, inputs, current):
    runner = make_runner()
    runner.run(inputs)
    fleet.processes["h1"] = current

    assert ran(runner.run(inputs))["start[h1]"] == ("process[h1] is gone",)


def test_a_restarted_process_that_passed_its_check_replaces_the_recorded_identity(
    make_runner, fleet, inputs, run_dir
):
    runner = make_runner()
    runner.run(inputs)
    fleet.processes["h1"] = Refreshed({"host": "h1", "generation": 7})

    result = runner.run(inputs)
    entry = run_record.read(run_dir)["stages"]["start[h1]"]

    assert ran(result) == {
        "check[h1]": ("process[h1] changed",),
        "report": ("process[h1] changed",),
    }
    assert entry["products"]["process"] == {"host": "h1", "generation": 7}
    assert entry["processes"] == [{"name": "server", "host": "h1", "generation": 7}]


def test_a_held_process_keeps_its_recorded_identity_without_an_observation(
    make_runner, fleet, inputs, run_dir
):
    runner = make_runner()
    runner.run(inputs)
    fleet.processes["h1"] = Held(None)

    result = runner.run(inputs)

    assert ran(result) == {}
    assert run_record.read(run_dir)["stages"]["start[h1]"]["observed_at"] == {}


@pytest.mark.parametrize(("elapsed", "reruns"), [(30.0, False), (90.0, True)])
def test_a_recent_observation_skips_the_live_check_until_its_maximum_age(
    make_runner, fleet, inputs, elapsed, reruns
):
    now = [1000.0]
    runner = make_runner(max_age={"process": 60.0}, clock=lambda: now[0])
    runner.run(inputs)
    fleet.processes.clear()
    now[0] += elapsed

    assert ("start[h1]" in ran(runner.run(inputs))) is reruns


def test_a_failing_live_check_ends_the_run_and_names_the_fact(make_runner, fleet, inputs):
    runner = make_runner()
    runner.run(inputs)
    fleet.processes["h1"] = OSError("host unreachable")

    with pytest.raises(OSError, match="host unreachable") as raised:
        runner.run(inputs)
    assert any("process[h1]" in note for note in raised.value.__notes__)


def test_a_changed_output_file_invalidates_every_later_stage_before_it_reruns(
    make_runner, inputs, run_dir
):
    runner = make_runner()
    runner.run(inputs)
    (run_dir / "stages/fetch/attempt-1/fetch.txt").write_text("edited")

    runner.run(inputs, until="fetch")
    record = run_record.read(run_dir)

    assert record["stages"]["fetch"]["attempt"] == 2
    assert {
        name: entry["invalidation"]
        for name, entry in record["stages"].items()
        if entry["status"] == "invalidated"
    } == dict.fromkeys(ALL[1:], "output of fetch changed")
    assert ran(runner.run(inputs)) == dict.fromkeys(ALL[1:], ("output of fetch changed",))


def test_a_changed_stage_definition_reruns_the_stage(make_runner, inputs, edit_record):
    runner = make_runner()
    runner.run(inputs)
    edit_record(lambda record: record["stages"]["report"].update(definition="sha256:" + "0" * 64))

    assert ran(runner.run(inputs)) == {"report": ("the stage definition changed",)}


def test_a_failed_stage_ends_the_run_with_its_record_and_recovery(
    make_runner, fleet, inputs, run_dir
):
    fleet.failures["check[h1]"] = RuntimeError("boom")

    with pytest.raises(StageFailed, match=r"check\[h1\] failed: boom") as raised:
        make_runner().run(inputs)
    entry = run_record.read(run_dir)["stages"]["check[h1]"]

    assert raised.value.key == "check[h1]"
    assert entry["status"] == "failed"
    assert entry["failure"]["recovery"] == "serve.md#checking"
    assert "check[h2]" not in run_record.read(run_dir)["stages"]


def test_the_next_run_resumes_at_the_failed_stage_with_a_new_attempt(
    make_runner, fleet, inputs, run_dir
):
    runner = make_runner()
    fleet.failures["check[h1]"] = RuntimeError("boom")
    with pytest.raises(StageFailed):
        runner.run(inputs)
    del fleet.failures["check[h1]"]
    fleet.calls.clear()

    result = runner.run(inputs)

    assert fleet.calls == ["check[h1]", "check[h2]", "report"]
    assert ran(result)["check[h1]"] == ("attempt 1 failed",)
    assert run_record.read(run_dir)["stages"]["check[h1]"]["directory"] == (
        "stages/check/h1/attempt-2"
    )


@pytest.mark.parametrize(
    ("error", "status", "result"),
    [
        pytest.param(RuntimeError("boom"), "failed", ("error", "operation_failed", 4), id="error"),
        pytest.param(CheckFailed("bad"), "failed", ("failed_gate", "gate_failed", 1), id="check"),
        pytest.param(
            Exited({"exit_status": 1}), "failed", ("failed_gate", "gate_failed", 1), id="exit-1"
        ),
        pytest.param(
            Exited({"required_gbps": 10.0}),
            "failed",
            ("failed_gate", "gate_failed", 1),
            id="fabric",
        ),
        pytest.param(
            RemoteTimeout("h1", "check", "probe", Path("h1.log"), 5.0),
            "timeout",
            ("error", "stage_timeout", 4),
            id="timeout",
        ),
        pytest.param(
            Interrupted("lost the Job"), "interrupted", ("error", "operation_failed", 4), id="lost"
        ),
    ],
)
def test_a_stage_failure_records_its_status_and_command_result(
    make_runner, fleet, inputs, error, status, result
):
    fleet.failures["check[h1]"] = error

    with pytest.raises(StageFailed) as raised:
        make_runner().run(inputs)

    assert raised.value.record["status"] == status
    assert stage_result(raised.value.record, raised.value.__cause__) == result


def test_a_failure_context_is_kept_in_the_record(make_runner, fleet, inputs, run_dir):
    fleet.failures["check[h1]"] = Exited({"exit_status": 1, "host": "h1"})

    with pytest.raises(StageFailed):
        make_runner().run(inputs)

    assert run_record.read(run_dir)["stages"]["check[h1]"]["failure"]["context"] == {
        "exit_status": 1,
        "host": "h1",
    }


def test_an_interrupt_during_a_stage_records_it_cancelled(make_runner, fleet, inputs, run_dir):
    fleet.failures["check[h1]"] = KeyboardInterrupt()

    with pytest.raises(RunCancelled, match=r"check\[h1\] cancelled"):
        make_runner().run(inputs)

    assert run_record.read(run_dir)["stages"]["check[h1]"]["status"] == "cancelled"


@pytest.mark.parametrize(
    ("outcome", "match"),
    [
        pytest.param(Outcome(), "fetch must return products plan", id="products"),
        pytest.param(
            Outcome({"plan": "v1"}, live=(Path("/"),)),
            "live output / is not inside the attempt directory",
            id="live",
        ),
    ],
)
def test_run_refuses_an_outcome_that_breaks_the_stage_contract(
    make_runner, fleet, inputs, outcome, match
):
    actions = {**fleet.actions(), "fetch": lambda context: outcome}

    with pytest.raises(StageFailed, match=match):
        make_runner(actions=actions).run(inputs)


def test_run_refuses_an_output_that_is_no_regular_file(make_runner, fleet, inputs):
    fleet.hooks["fetch"] = lambda context: (context.directory / "link").symlink_to("/")

    with pytest.raises(StageFailed, match="link is not a regular file"):
        make_runner().run(inputs)


def test_live_outputs_are_recorded_without_a_digest(make_runner, fleet, inputs, run_dir):
    def report(context):
        (context.directory / "live").mkdir()
        (context.directory / "live" / "journal.jsonl").write_text("{}")
        return Outcome(live=(context.directory / "live",))

    make_runner(actions={**fleet.actions(), "report": report}).run(inputs)
    entry = run_record.read(run_dir)["stages"]["report"]

    assert entry["live_outputs"] == ["stages/report/attempt-1/live"]
    assert entry["outputs"] == []


def test_a_stop_request_ends_the_pass_at_the_next_instance(make_runner, fleet, inputs):
    stop = Stop()
    fleet.hooks["start[h1]"] = lambda context: stop.request()

    result = make_runner().run(inputs, stop=stop)

    assert result.stopped
    assert fleet.calls == ["fetch", "start[h1]"]


@pytest.mark.parametrize(("cancelled", "stopped"), [(True, True), (False, False)])
def test_a_cancelled_action_stops_the_run_only_when_its_stage_was_cancelled(
    make_runner, fleet, inputs, run_dir, cancelled, stopped
):
    stop = Stop()
    if cancelled:
        fleet.hooks["check[h1]"] = lambda context: stop.cancel("check")
    fleet.failures["check[h1]"] = Cancelled()

    if stopped:
        assert make_runner().run(inputs, stop=stop).stopped
    else:
        with pytest.raises(StageFailed):
            make_runner().run(inputs, stop=stop)
    status = run_record.read(run_dir)["stages"]["check[h1]"]["status"]
    assert status == ("cancelled" if cancelled else "failed")


def test_a_spent_product_reruns_its_producer_and_the_pass_again(make_runner, fleet, inputs):
    def spend(context):
        if fleet.calls.count("check[h1]") == 1:
            raise Spent("plan", "", "the plan was used")

    fleet.hooks["check[h1]"] = spend

    result = make_runner().run(inputs)

    assert fleet.calls.count("fetch") == 2
    assert ran(result)["check[h1]"] == ("attempt 1 failed",)


def test_a_product_spent_twice_in_one_run_ends_it(make_runner, fleet, inputs):
    fleet.failures["check[h1]"] = Spent("plan", "", "the plan was used")

    with pytest.raises(RuntimeError, match="plan was spent twice"):
        make_runner().run(inputs)


def test_concurrent_instances_all_pass_in_threads(make_runner, fleet, inputs, run_dir):
    make_runner(concurrency=2).run(inputs)
    stages = run_record.read(run_dir)["stages"]

    assert {stages[name]["status"] for name in ALL} == {"passed"}


def test_a_concurrent_failure_reports_the_first_instance_and_names_the_others(
    make_runner, fleet, inputs
):
    fleet.failures["start[h1]"] = RuntimeError("h1 down")
    fleet.failures["start[h2]"] = RuntimeError("h2 down")

    with pytest.raises(StageFailed, match=r"start\[h1\] failed") as raised:
        make_runner(concurrency=2).run(inputs)

    assert raised.value.others == ("start[h2]",)


def test_a_concurrent_failure_keeps_the_evidence_of_the_instances_that_passed(
    make_runner, fleet, inputs, run_dir
):
    fleet.failures["start[h1]"] = RuntimeError("h1 down")

    with pytest.raises(StageFailed):
        make_runner(concurrency=2).run(inputs)

    assert run_record.read(run_dir)["stages"]["start[h2]"]["status"] == "passed"


def test_a_stop_request_lets_running_concurrent_instances_finish(make_runner, fleet, inputs):
    stop = Stop()
    fleet.hooks["fetch"] = lambda context: stop.request()

    result = make_runner(concurrency=2).run(inputs, stop=stop)

    assert result.stopped
    assert fleet.calls == ["fetch"]


def test_a_cancelled_concurrent_stage_records_its_instances_cancelled(
    make_runner, fleet, inputs, run_dir
):
    stop = Stop()

    def cancel(context):
        stop.cancel("start")
        raise Cancelled

    fleet.hooks["start[h1]"] = cancel
    fleet.hooks["start[h2]"] = cancel

    assert make_runner(concurrency=2).run(inputs, stop=stop).stopped
    stages = run_record.read(run_dir)["stages"]
    assert {stages["start[h1]"]["status"], stages["start[h2]"]["status"]} == {"cancelled"}


def test_run_refuses_a_run_directory_other_users_may_enter(make_runner, inputs, run_dir):
    run_dir.mkdir(mode=0o755)
    os.chmod(run_dir, 0o755)

    with pytest.raises(ValueError, match="mode 0755"):
        make_runner().run(inputs)


def test_run_refuses_a_directory_that_holds_files_but_no_record(make_runner, inputs, run_dir):
    run_dir.mkdir(mode=0o700)
    (run_dir / "stray.txt").write_text("")

    with pytest.raises(ValueError, match=r"holds stray\.txt but no run record"):
        make_runner().run(inputs)


def test_run_removes_the_temporary_record_of_a_killed_first_write(
    make_runner, inputs, run_dir, monkeypatch
):
    run_dir.mkdir(mode=0o700)
    written = []
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", lambda source, target: written.append(source))
        replace_private(run_dir / run_record.RECORD, "{}")
    [left] = written
    left.write_text("{")

    make_runner().run(inputs)

    assert not left.exists()


def test_run_refuses_a_run_directory_of_another_target(make_runner, inputs):
    make_runner(target="dev").run(inputs)

    with pytest.raises(ValueError, match="holds a dev run"):
        make_runner().run(inputs)


def test_run_refuses_a_directory_another_runner_holds(make_runner, inputs, run_dir):
    run_dir.mkdir(mode=0o700)

    with run_record.locked(run_dir), pytest.raises(RunLocked, match="another runner holds"):
        make_runner().run(inputs)


def test_a_run_continues_after_its_process_failed_to_write_the_record(
    make_runner, fleet, inputs, run_dir, monkeypatch
):
    write = run_record.write

    def full(directory, body):
        if body["lock"] is None:
            raise OSError(errno.ENOSPC, "No space left on device")
        write(directory, body)

    runner = make_runner()
    with monkeypatch.context() as patch:
        patch.setattr(run_record, "write", full)
        with pytest.raises(OSError, match="No space left"):
            runner.run(inputs)

    runner.run(inputs)

    assert run_record.read(run_dir)["lock"] is None


def test_run_refuses_a_recorded_owner_that_still_runs(make_runner, inputs, edit_record):
    make_runner().run(inputs)
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as other:
        ticks = processes.stat(other.pid).start_ticks
        owner = {**run_record.owner(), "pid": other.pid, "start_ticks": ticks}
        edit_record(lambda record: record.update(lock={"owner": owner, "acquired_at": 1.0}))

        with pytest.raises(RunLocked, match=r"without holding run\.lock"):
            make_runner().run(inputs)
        other.kill()


def stale_owner():
    """Lock owner on another host."""
    return {**run_record.owner(), "hostname": "elsewhere"}


def interrupt(stage, **fields):
    """Record change that leaves a stage running under a stale lock."""

    def change(record):
        record["stages"][stage].update(status="running", ended_at=None, **fields)
        record["lock"] = {"owner": stale_owner(), "acquired_at": 1.0}

    return change


def test_a_stale_lock_is_kept_and_its_running_stage_runs_again(
    make_runner, fleet, inputs, run_dir, edit_record
):
    runner = make_runner()
    runner.run(inputs)
    edit_record(interrupt("check[h1]"))
    fleet.calls.clear()

    result = runner.run(inputs)
    record = run_record.read(run_dir)

    assert result.stale_lock == stale_owner()
    assert record["stale_locks"][0]["owner"] == stale_owner()
    assert ran(result) == {"check[h1]": ("attempt 1 interrupted",)}
    assert record["stages"]["check[h1]"]["attempt"] == 2


def test_a_stale_lock_is_noted_on_the_failure_of_the_run_that_found_it(
    make_runner, fleet, inputs, edit_record
):
    runner = make_runner()
    runner.run(inputs)
    edit_record(interrupt("check[h1]"))
    fleet.failures["check[h1]"] = RuntimeError("boom")

    with pytest.raises(StageFailed) as raised:
        runner.run(inputs)

    assert raised.value.stale_lock == stale_owner()
    assert any("stale lock of pid" in note for note in raised.value.__notes__)


def test_recovery_stops_the_helpers_of_an_interrupted_stage(
    make_runner, inputs, run_dir, edit_record
):
    runner = make_runner()
    runner.run(inputs)
    helper = run_dir / "stages/check/h1/attempt-1/command.log.0.stage.json"
    helper.write_text('{"status": "running", "pid": 4242, "boot_id": "earlier-boot"}')
    edit_record(interrupt("check[h1]"))

    runner.run(inputs)

    assert '"status": "recovered"' in helper.read_text()


def test_an_adoptable_action_resumes_the_interrupted_attempt(
    make_runner, fleet, inputs, run_dir, edit_record
):
    seen = []
    fleet.hooks["check[h1]"] = lambda context: seen.append(context.resumed)
    actions = {**fleet.actions(), "check": Adoptable(fleet.act, lambda previous: True)}
    runner = make_runner(actions=actions)
    runner.run(inputs)
    edit_record(interrupt("check[h1]", jobs=["job-a"]))

    result = runner.run(inputs)
    entry = run_record.read(run_dir)["stages"]["check[h1]"]

    assert ran(result) == {"check[h1]": ("resumes interrupted attempt 1",)}
    assert seen == [False, True]
    assert (entry["attempt"], entry["jobs"]) == (1, ["job-a"])


def test_a_failed_adoption_ends_the_run_before_any_stage(make_runner, fleet, inputs, edit_record):
    def adopt(previous):
        raise OSError("cluster unreachable")

    runner = make_runner(actions={**fleet.actions(), "check": Adoptable(fleet.act, adopt)})
    runner.run(inputs)
    edit_record(interrupt("check[h1]", jobs=["job-a"]))

    with pytest.raises(OSError, match="cluster unreachable"):
        runner.run(inputs)


def test_an_action_records_its_jobs_and_their_uids(make_runner, fleet, inputs, run_dir):
    def jobs(context):
        context.record_jobs(["job-a", "job-a"])
        context.record_job_uid("job-a", "uid-1")
        assert context.job_uids == {"job-a": "uid-1"}

    fleet.hooks["check[h1]"] = jobs
    make_runner().run(inputs)
    entry = run_record.read(run_dir)["stages"]["check[h1]"]

    assert (entry["jobs"], entry["job_uids"]) == (["job-a"], {"job-a": "uid-1"})


@pytest.mark.parametrize(
    ("call", "match"),
    [
        pytest.param(lambda c: c.record_jobs(["Bad_Job"]), "DNS-1123", id="name"),
        pytest.param(lambda c: c.record_job_uid("job-z", "u"), "job-z is not one", id="uid"),
        pytest.param(lambda c: c.jobs_deleted(["job-z"]), "job-z are not stale", id="deleted"),
        pytest.param(lambda c: c.product("process", "h1"), "does not run after start", id="prod"),
        pytest.param(lambda c: c.outputs("report"), "does not run after report", id="outputs"),
        pytest.param(lambda c: c.forget("check", "h1"), "still runs", id="forget"),
    ],
)
def test_a_stage_context_refuses_a_call_outside_its_stage(make_runner, fleet, inputs, call, match):
    fleet.hooks["fetch"] = call

    with pytest.raises(StageFailed, match=match):
        make_runner().run(inputs)


def test_a_new_attempt_takes_over_the_jobs_of_the_earlier_one(make_runner, fleet, inputs, run_dir):
    runner = make_runner()
    fleet.hooks["check[h1]"] = lambda context: context.record_jobs(["job-a"])
    fleet.failures["check[h1]"] = RuntimeError("boom")
    with pytest.raises(StageFailed):
        runner.run(inputs)
    del fleet.failures["check[h1]"]
    stale = []

    def delete(context):
        stale.append(context.stale_jobs)
        context.jobs_deleted(["job-a"])

    fleet.hooks["check[h1]"] = delete
    runner.run(inputs)

    assert stale == [("job-a",)]
    assert run_record.read(run_dir)["stages"]["check[h1]"]["stale_jobs"] == []


def test_a_stage_context_reads_earlier_products_and_outputs(make_runner, fleet, inputs, run_dir):
    seen = {}

    def read(context):
        seen.update(
            plan=context.product("plan"),
            outputs=context.outputs("start", "h1"),
            sibling=context.sibling("h2"),
        )

    fleet.hooks["check[h1]"] = read
    make_runner().run(inputs)

    assert seen == {
        "plan": "v1",
        "outputs": run_dir / "stages/start/h1/attempt-1",
        "sibling": None,
    }


def test_a_failed_stage_of_an_instance_that_left_the_fleet_is_invalidated(
    make_runner, fleet, inputs, run_dir
):
    fleet.failures["check[h2]"] = RuntimeError("boom")
    with pytest.raises(StageFailed):
        make_runner().run(inputs)

    make_runner(topology=StaticTopology({"H": ("h1",)})).run(inputs)
    entries = run_record.read(run_dir)["stages"]

    assert entries["check[h2]"]["status"] == "invalidated"
    assert entries["start[h2]"]["status"] == "passed"

    fleet.failures.clear()
    reason = "the last run did not include this instance"
    assert ran(make_runner().run(inputs))["check[h2]"] == (reason,)


def test_a_forgotten_instance_that_returns_gets_a_new_attempt_directory(
    make_runner, fleet, inputs, run_dir
):
    make_runner().run(inputs)
    fleet.hooks["report"] = lambda context: context.forget("check", "h2")
    smaller = make_runner(topology=StaticTopology({"H": ("h1",)}))

    smaller.run({**inputs, "tuning": Input.value(2, "flag")})

    assert "check[h2]" not in run_record.read(run_dir)["stages"]

    fleet.hooks.clear()
    make_runner().run(inputs)

    assert run_record.read(run_dir)["stages"]["check[h2]"]["attempt"] == 2


@pytest.mark.parametrize(
    ("instances", "match"), [(("h 1",), "must match"), (("h1", "h1"), "repeat a name")]
)
def test_run_refuses_topology_instances_it_cannot_record(make_runner, inputs, instances, match):
    with pytest.raises(ValueError, match=match):
        make_runner(topology=StaticTopology({"H": instances})).run(inputs)


@pytest.mark.slow
@pytest.mark.parametrize(("argv", "exit_code"), [(["true"], 0), (["false"], 1)])
def test_a_command_stage_records_its_argv_and_exit_code(
    make_runner, fleet, inputs, run_dir, argv, exit_code
):
    actions = {**fleet.actions(), "report": Command(lambda context: argv)}

    if exit_code:
        with pytest.raises(StageFailed, match="false exited 1"):
            make_runner(actions=actions).run(inputs)
    else:
        make_runner(actions=actions).run(inputs)
    command = run_record.read(run_dir)["stages"]["report"]["command"]

    assert command == {
        "argv": argv,
        "cwd": "stages/report/attempt-1",
        "exit_code": exit_code,
        "log": "stages/report/attempt-1/command.log",
    }


@pytest.mark.slow
def test_a_command_stage_returns_the_outcome_its_command_wrote(make_runner, fleet, inputs, run_dir):
    def plan(context):
        return Outcome({"plan": (context.directory / "out.txt").read_text().strip()})

    argv = [sys.executable, "-c", "open('out.txt', 'w').write('v9')"]
    actions = {**fleet.actions(), "fetch": Command(lambda context: argv, outcome=plan)}

    make_runner(actions=actions).run(inputs, until="fetch")

    assert run_record.read(run_dir)["stages"]["fetch"]["products"] == {"plan": "v9"}


def test_a_changed_layout_reruns_the_other_instances_of_its_stage(
    make_runner, fleet, inputs, run_dir
):
    runner = make_runner()
    runner.run(inputs)
    del fleet.processes["h1"]
    fleet.layouts["h1"] = "L2"

    result = runner.run(inputs)

    assert ran(result)["start[h2]"] == ("layout[h1] changed",)
    assert run_record.read(run_dir)["stages"]["start[h2]"]["attempt"] == 2


def test_concurrent_instances_print_their_lines_in_instance_order(
    make_runner, fleet, inputs, capsys
):
    finished = threading.Event()
    fleet.hooks["start[h1]"] = lambda context: (finished.wait(1), print("h1 started"))
    fleet.hooks["start[h2]"] = lambda context: (print("h2 started"), finished.set())

    make_runner(concurrency=2).run(inputs, until="start")

    assert capsys.readouterr().out == "h1 started\nh2 started\n"


def test_an_interrupt_in_a_concurrent_instance_cancels_the_run(make_runner, fleet, inputs, run_dir):
    fleet.failures["start[h1]"] = KeyboardInterrupt()

    with pytest.raises(RunCancelled, match=r"start\[h1\] cancelled"):
        make_runner(concurrency=2).run(inputs)

    assert run_record.read(run_dir)["stages"]["start[h1]"]["status"] == "cancelled"


@pytest.mark.parametrize(
    ("call", "match"),
    [
        (lambda topology: topology.instances("G"), "no instances for scope G"),
        (lambda topology: topology.capable("gpu", "h1"), "does not describe capability gpu"),
        (lambda topology: topology.related("group", "h1"), "relation group has no entry for h1"),
    ],
)
def test_static_topology_refuses_what_it_does_not_describe(call, match):
    with pytest.raises(ValueError, match=match):
        call(StaticTopology({"H": ("h1",)}))
