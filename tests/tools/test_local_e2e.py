"""Tests for the local end-to-end check."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from tools.maintenance import local_e2e

STATUS = {"data": {"problems": [], "live": [{"key": "router_identity", "state": "holds"}]}}
ASK = {"data": {"output_tokens": 4, "engines": {"prefill": "n1", "decode": "n3"}}}


class Fleet:
    """Fake narwhal command that records each call and responds from a table."""

    def __init__(self, **answers: tuple[int, str]) -> None:
        self.answers = {"status": (0, json.dumps(STATUS)), "ask": (0, json.dumps(ASK)), **answers}
        self.calls: list[str] = []

    def __call__(
        self, arguments: Sequence[str], directory: Path
    ) -> subprocess.CompletedProcess[str]:
        """Respond to one command by its action."""
        action = arguments[1]
        self.calls.append(action)
        code, output = self.answers.get(action, (0, ""))
        return subprocess.CompletedProcess(list(arguments), code, output, "refused")


def reports(capsys: pytest.CaptureFixture[str]) -> list[dict]:
    """JSON lines that the check printed."""
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_the_check_runs_every_step_and_removes_the_fleet(tmp_path, capsys):
    fleet = Fleet()

    assert local_e2e.check(tmp_path, fleet) == 0

    assert fleet.calls == ["init", "plan", "run", "status", "ask", "down"]
    assert reports(capsys)[-1]["passed"] is True


def test_a_failed_stage_fails_the_check_and_still_removes_the_fleet(tmp_path, capsys):
    fleet = Fleet(run=(1, ""))

    assert local_e2e.check(tmp_path, fleet) == 1

    assert fleet.calls == ["init", "plan", "run", "down"]
    failed, *_, summary = [row for row in reports(capsys) if not row["passed"]]
    assert (failed["step"], failed["exit_status"], failed["output"]) == ("run", 1, "refused")
    assert summary["error"] == "run exited 1"


@pytest.mark.parametrize(
    ("answers", "problem"),
    [
        (
            {"status": (0, json.dumps({"data": {"live": [{"key": "verify", "state": "gone"}]}}))},
            "verify: gone",
        ),
        ({"status": (0, json.dumps({"data": {"live": []}}))}, "no live check"),
        ({"status": (0, "not json")}, "no JSON result"),
        (
            {
                "ask": (
                    0,
                    json.dumps({"data": {"output_tokens": 0, "engines": ASK["data"]["engines"]}}),
                )
            },
            "no output token",
        ),
        (
            {"ask": (0, json.dumps({"data": {"output_tokens": 3, "engines": {"prefill": "n1"}}}))},
            "no decode engine",
        ),
    ],
    ids=["check-gone", "no-checks", "no-json", "empty-reply", "no-decode"],
)
def test_a_result_with_a_problem_fails_the_check(tmp_path, capsys, answers, problem):
    fleet = Fleet(**answers)

    assert local_e2e.check(tmp_path, fleet) == 1

    assert fleet.calls[-1] == "down"
    assert problem in reports(capsys)[-1]["error"]


def test_a_failed_removal_fails_a_check_that_passed_until_then(tmp_path, capsys):
    assert local_e2e.check(tmp_path, Fleet(down=(2, ""))) == 1
    assert reports(capsys)[-1]["error"] == "down exited 2"


def test_an_interrupted_check_still_removes_the_fleet(tmp_path):
    calls: list[str] = []

    def interrupted(arguments: Sequence[str], directory: Path) -> subprocess.CompletedProcess[str]:
        calls.append(arguments[1])
        if arguments[1] == "run":
            raise KeyboardInterrupt
        return subprocess.CompletedProcess(list(arguments), 0, "", "")

    with pytest.raises(KeyboardInterrupt):
        local_e2e.check(tmp_path, interrupted)

    assert calls == ["init", "plan", "run", "down"]


def test_a_reported_problem_or_a_result_that_is_no_object_fails_the_check(tmp_path, capsys):
    reported = {"data": {"problems": ["engine-2 is gone"], "live": STATUS["data"]["live"]}}

    assert local_e2e.check(tmp_path, Fleet(status=(0, json.dumps(reported)))) == 1
    assert "engine-2 is gone" in reports(capsys)[-1]["error"]
    assert local_e2e.check(tmp_path, Fleet(status=(0, "[]"))) == 1
    assert "no JSON result" in reports(capsys)[-1]["error"]


def test_a_restarted_and_checked_process_holds(tmp_path):
    restarted = {"data": {"live": [{"key": "engine_identity", "state": "restarted and checked"}]}}

    assert local_e2e.check(tmp_path, Fleet(status=(0, json.dumps(restarted)))) == 0
