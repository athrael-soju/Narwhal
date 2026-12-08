"""Tests for the result rows and printed lines of the deploy commands."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from narwhal import command_results
from narwhal.deployment.pipeline import command_rows
from narwhal.deployment.pipeline.run_record import LEFT_FLEET
from narwhal.deployment.pipeline.runner.contract import Decision, LiveCheck
from narwhal.deployment.provision.reuse import Check
from narwhal.deployment.spec import fleet_spec

RUN = "b" * 32


def json_result(capsys, callback):
    """JSON result printed by a deploy command that runs a callback."""
    command_results.invoke("deploy", ["--format", "json"], lambda argv: callback())
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("check", "line"),
    [
        pytest.param(Check(RUN, "/runs/a"), f"reuses run {RUN}'s evidence", id="reused"),
        pytest.param(
            Check(RUN, "/runs/a", ("tuning differs",)),
            f"reuse of run {RUN} blocked: tuning differs",
            id="blocked",
        ),
        pytest.param(
            Check(RUN, "/runs/a", (), ("the host fingerprints",)),
            f"reuses run {RUN}'s evidence if the host fingerprints match",
            id="pending",
        ),
    ],
)
def test_reuse_row_states_the_comparison_with_the_earlier_run(check, line):
    row, said = command_rows.reuse_row(check)

    assert said == line
    assert row["reused"] is check.reusable


@pytest.mark.parametrize(
    ("decision", "line"),
    [
        pytest.param(Decision("fetch", True, ("config changed",)), "fetch: runs; config changed"),
        pytest.param(Decision("fetch", False, ()), "fetch: skipped; its recorded result holds"),
        pytest.param(
            Decision("start[h1]", False, (), ("process[h1]",)),
            "start[h1]: skipped unless run finds a change; process[h1] not observed",
        ),
        pytest.param(
            Decision("profile", False, ("no attempt yet",), (), Check(RUN, "/runs/a")),
            f"profile: reuses run {RUN}'s evidence; no attempt yet",
        ),
        pytest.param(
            Decision("profile", True, ("no attempt yet",), (), Check(RUN, "/r", ("x differs",))),
            f"profile: runs; no attempt yet; reuse of run {RUN} blocked: x differs",
        ),
    ],
)
def test_decision_rows_print_one_line_for_each_decision(capsys, decision, line):
    rows = command_rows.decision_rows([decision])

    assert capsys.readouterr().out == line + "\n"
    assert rows[0]["stage"] == decision.key


@pytest.mark.usefixtures("rich_loaded")
def test_decision_rows_draw_the_plan_table_on_a_console():
    output = io.StringIO()
    console = Console(file=output, width=120, color_system=None)

    command_rows.decision_rows([Decision("discover", True, ("discovery changed",))], console)

    assert "discover" in output.getvalue()
    assert "discovery changed" in output.getvalue()


def stage_record():
    """Run record with a passed stage, a reused stage and a failed stage."""
    base = {"attempt": 1, "failure": None, "reused": None}
    return {
        "stages": {
            "access[h1]": {**base, "status": "passed", "directory": "stages/access/h1/attempt-1"},
            "profile": {
                **base,
                "status": "passed",
                "directory": "stages/profile/attempt-1",
                "reused": {"run_id": RUN, "run": "/runs/a"},
            },
            "preflight[r1]": {
                **base,
                "status": "failed",
                "attempt": 2,
                "directory": "stages/preflight/r1/attempt-2",
                "failure": {
                    "message": "budget exceeded",
                    "recovery": "measure/preflight.md#run-preflight",
                },
            },
        }
    }


def test_stage_rows_return_every_stage_and_the_stopped_ones(tmp_path, capsys):
    rows, stopped = command_rows.stage_rows(stage_record(), tmp_path)

    assert [row["stage"] for row in rows] == ["access[h1]", "profile", "preflight[r1]"]
    assert rows[1]["reused_from"] == RUN
    assert stopped == [rows[2]]
    assert stopped[0]["recovery"].endswith("measure/preflight/#run-preflight")
    assert "preflight[r1]: failed, attempt 2" in capsys.readouterr().out


def test_stage_rows_leave_out_the_failed_stage_of_an_instance_that_left(tmp_path):
    record = stage_record()
    left = {"status": "invalidated", "failure": None, "invalidation": LEFT_FLEET}
    record["stages"]["preflight[r1]"].update(left)

    rows, stopped = command_rows.stage_rows(record, tmp_path, quiet=True)

    assert [row["stage"] for row in rows] == ["access[h1]", "profile"]
    assert stopped == []


def test_stage_rows_print_nothing_when_quiet(tmp_path, capsys):
    command_rows.stage_rows(stage_record(), tmp_path, quiet=True)

    assert capsys.readouterr().out == ""


def test_stopped_stages_record_a_failed_gate_for_each_stage(tmp_path, capsys):
    _, stopped = command_rows.stage_rows(stage_record(), tmp_path, quiet=True)

    result = json_result(capsys, lambda: command_rows.stopped_stages(stopped) or 0)

    assert result["status"] == "failed_gate"
    assert [(e["code"], e["stage"]) for e in result["errors"]] == [("failed_gate", "preflight[r1]")]


def test_invalid_reports_each_problem_as_invalid_input(capsys):
    result = json_result(capsys, lambda: command_rows.invalid("plan", ["--fleet: missing"]) or 0)

    assert result["status"] == "invalid_input"
    assert [e["message"] for e in result["errors"]] == ["--fleet: missing"]


def test_slo_row_prints_the_targets_fleet_limits_wrote(tmp_path, capsys):
    attempt = tmp_path / "stages/fleet-limits/attempt-1"
    attempt.mkdir(parents=True)
    (attempt / "fleet.json").write_text('{"slo": {"ttft_s": 2.5, "tpot_s": 0.05}}')
    entry = {"stage": "fleet-limits", "status": "passed", "directory": str(attempt)}

    targets = command_rows.slo_row({"stages": {"fleet-limits": entry}}, tmp_path)

    assert targets == {"ttft_s": 2.5, "tpot_s": 0.05, "origin": "configured"}
    assert capsys.readouterr().out == "slo: ttft 2.5s, tpot 0.05s, configured\n"


def test_live_rows_print_each_check_with_its_detail(capsys):
    checks = [LiveCheck("process[h1]", "start[h1]", "unreadable", "timeout")]

    rows = command_rows.live_rows(checks)

    assert rows == [
        {"key": "process[h1]", "stage": "start[h1]", "state": "unreadable", "detail": "timeout"}
    ]
    assert capsys.readouterr().out == "process[h1]: unreadable: timeout\n"


@pytest.mark.parametrize(
    ("states", "unobserved", "degraded"),
    [
        ((), False, False),
        (("holds", "restarted and checked"), False, False),
        (("holds", "gone"), False, True),
        (("holds", "not recorded"), False, False),
        (("not observed",), False, True),
        (("not observed",), True, False),
    ],
)
def test_degraded_says_whether_a_recorded_process_or_route_does_not_hold(
    states, unobserved, degraded
):
    checks = [LiveCheck(f"fact[{n}]", "stage", state) for n, state in enumerate(states)]

    assert command_rows.degraded(checks, unobserved=unobserved) is degraded


@pytest.mark.parametrize(
    ("until", "trial", "stage"),
    [("roles", None, "roles"), (None, "trial.json", "trial"), (None, None, "monitoring")],
)
def test_until_picks_the_option_then_the_trial_then_the_last_stage(until, trial, stage):
    args = argparse.Namespace(until=until, trial=trial)

    assert command_rows.until(args, "monitoring") == stage


FLEET = """apiVersion: {api}
kind: {kind}
metadata:
  namespace: {namespace}
spec:
  ssh:
    monitoring:
      fleetName: {name}
"""


@pytest.fixture
def fleet_file(tmp_path):
    """Function that writes a fleet file with a fleet name and a namespace."""

    def write(name="second-fleet", namespace="team-a"):
        path = tmp_path / "narwhal-fleet.yaml"
        text = FLEET.format(
            api=fleet_spec.API_VERSION, kind=fleet_spec.KIND, namespace=namespace, name=name
        )
        path.write_text(text)
        return path

    return write


@pytest.mark.parametrize(
    ("target", "name", "expected"),
    [
        ("ssh", "second-fleet", "second-fleet"),
        ("kubernetes", "second-fleet", "team-a"),
        ("ssh", "Not A Label", "first-fleet"),
    ],
)
def test_default_run_names_the_run_directory_after_the_fleet(fleet_file, target, name, expected):
    args = argparse.Namespace(fleet=fleet_file(name=f"'{name}'"), target=target)

    assert command_rows.default_run(args) == command_rows.RUNS / expected


def test_default_run_falls_back_to_the_first_fleet_for_an_unreadable_file(tmp_path):
    (tmp_path / "fleet.yaml").write_text("plain text")

    assert command_rows.default_run(argparse.Namespace(fleet=tmp_path / "fleet.yaml")) == Path(
        ".narwhal/runs/first-fleet"
    )


@pytest.mark.parametrize(
    ("fleet", "match"), [(None, "--run: name the run directory"), ("missing.yaml", "no such file")]
)
def test_default_run_refuses_a_fleet_it_cannot_name(tmp_path, fleet, match):
    args = argparse.Namespace(fleet=None if fleet is None else tmp_path / fleet)

    with pytest.raises(ValueError, match=match):
        command_rows.default_run(args)
