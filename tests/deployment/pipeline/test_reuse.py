"""Test copying reusable stage evidence with `--reuse-from`."""

from __future__ import annotations

import pytest

from narwhal.deployment.pipeline import run_record
from narwhal.deployment.pipeline.runner.contract import Input, StageFailed


@pytest.fixture
def earlier(make_runner, fleet, inputs, tmp_path):
    """Directory of a finished earlier run of the same fleet."""
    directory = tmp_path / "earlier"
    make_runner(directory=directory).run(inputs)
    fleet.calls.clear()
    return directory


def report_decision(result):
    """Find the decision for `report`."""
    return next(decision for decision in result.decisions if decision.key == "report")


def test_run_copies_a_reusable_stage_whose_digests_all_match(
    make_runner, fleet, inputs, run_dir, earlier
):
    result = make_runner().run(inputs, reuse_from=earlier)
    source = run_record.read(earlier)
    entry = run_record.read(run_dir)["stages"]["report"]

    assert not report_decision(result).ran
    assert report_decision(result).reuse.reusable
    assert "report" not in fleet.calls
    assert entry["status"] == "passed"
    assert entry["reused"]["run_id"] == source["run_id"]
    assert entry["reused"]["measured_at"] == source["stages"]["report"]["ended_at"]
    assert (run_dir / "stages/report/attempt-1/report.txt").read_text() == "report v1"


def test_a_copied_stage_holds_on_the_next_run(make_runner, fleet, inputs, earlier):
    runner = make_runner()
    runner.run(inputs, reuse_from=earlier)
    fleet.calls.clear()

    runner.run(inputs)

    assert fleet.calls == []


def test_run_hands_the_copied_files_to_place(make_runner, inputs, earlier):
    placed = []

    make_runner(place=lambda context, files: placed.append((context.stage, files))).run(
        inputs, reuse_from=earlier
    )

    assert [(stage, [item.path for item in files]) for stage, files in placed] == [
        ("report", ["report.txt"])
    ]


@pytest.mark.parametrize(
    ("change", "mismatch"),
    [
        pytest.param({"generation": 2}, "process[h1] differs, process[h2] differs", id="process"),
        pytest.param({"tuning": 2}, "tuning differs", id="input"),
    ],
)
def test_run_reruns_a_reusable_stage_and_names_each_mismatch(
    make_runner, fleet, inputs, earlier, change, mismatch
):
    fleet.generation = change.get("generation", 1)
    if "tuning" in change:
        inputs = {**inputs, "tuning": Input.value(change["tuning"], "flag")}
    run_id = run_record.read(earlier)["run_id"]

    result = make_runner().run(inputs, reuse_from=earlier)

    assert report_decision(result).ran
    assert report_decision(result).reasons[-1] == f"reuse of run {run_id} blocked: {mismatch}"


def test_run_reruns_a_stage_the_earlier_run_never_passed(make_runner, fleet, inputs, tmp_path):
    earlier = tmp_path / "earlier"
    make_runner(directory=earlier).run(inputs, until="check")
    run_id = run_record.read(earlier)["run_id"]

    result = make_runner().run(inputs, reuse_from=earlier)

    assert report_decision(result).reuse.mismatches == (f"run {run_id} has no report",)


def test_run_reruns_a_stage_whose_earlier_evidence_changed(make_runner, inputs, earlier):
    (earlier / "stages/report/attempt-1/report.txt").write_text("edited")

    result = make_runner().run(inputs, reuse_from=earlier)

    assert report_decision(result).ran
    assert "report.txt changed size or mode" in report_decision(result).reuse.mismatches[0]


@pytest.mark.parametrize(
    ("plan", "mismatches"),
    [("v1", ()), ("v2", ("host differs",))],
)
def test_run_compares_the_host_fingerprints_of_both_runs(
    make_runner, fleet, inputs, earlier, plan, mismatches
):
    fleet.plan = plan

    def fingerprint(read):
        return {"host": read("fetch", "fetch.txt").decode()}

    result = make_runner(fingerprint=fingerprint).run(inputs, reuse_from=earlier)

    assert report_decision(result).reuse.mismatches == mismatches


def test_an_unreadable_earlier_fingerprint_blocks_reuse(make_runner, inputs, earlier):
    def fingerprint(read):
        return {"host": read("discover", "hosts.json").decode()}

    result = make_runner(fingerprint=fingerprint).run(inputs, reuse_from=earlier)

    assert report_decision(result).reuse.mismatches[0].startswith("the host fingerprints of run")


def test_plan_names_what_a_new_run_directory_must_match_first(make_runner, inputs, earlier):
    check = report_decision(make_runner().plan(inputs, reuse_from=earlier)).reuse

    assert check.mismatches == ()
    assert check.pending
    assert not check.reusable


@pytest.mark.parametrize(
    ("source", "match"),
    [
        pytest.param("run", "the run directory itself", id="itself"),
        pytest.param("missing", "is not a run directory", id="missing"),
        pytest.param("empty", "holds no run record to reuse", id="empty"),
    ],
)
def test_run_refuses_an_earlier_run_directory_it_cannot_reuse(
    make_runner, inputs, tmp_path, run_dir, source, match
):
    (tmp_path / "empty").mkdir(mode=0o700)

    with pytest.raises(ValueError, match=match):
        make_runner().run(inputs, reuse_from=tmp_path / source)


def test_a_failed_copy_ends_the_run_with_the_stage_failed(make_runner, inputs, run_dir, earlier):
    def place(context, files):
        raise OSError("disk full")

    with pytest.raises(StageFailed, match="report failed: disk full"):
        make_runner(place=place).run(inputs, reuse_from=earlier)

    assert run_record.read(run_dir)["stages"]["report"]["status"] == "failed"


def test_plan_waits_for_the_host_fingerprints_of_a_new_run_directory(make_runner, inputs, earlier):
    def fingerprint(read):
        return {"host": read("fetch", "fetch.txt").decode()}

    result = make_runner(fingerprint=fingerprint).plan(inputs, reuse_from=earlier)

    assert "the host fingerprints, which fetch records" in report_decision(result).reuse.pending
