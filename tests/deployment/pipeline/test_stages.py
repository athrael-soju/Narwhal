"""Tests for stage time limits, interruption and supervised stage commands."""

from __future__ import annotations

import json
import signal
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from narwhal.deployment.pipeline import stages
from narwhal.deployment.pipeline.commands import (
    Interruption,
    RemoteError,
    RemoteTimeout,
    current_interruption,
    interruptible,
    stage_limit,
)

SLEEP = [sys.executable, "-c", "import time; time.sleep(30)"]


@pytest.mark.parametrize(
    ("env", "limit"),
    [
        pytest.param({}, 60.0, id="default"),
        pytest.param({"NARWHAL_STAGE_TIMEOUT_SECONDS": "5"}, 5.0, id="every-stage"),
        pytest.param(
            {
                "NARWHAL_STAGE_TIMEOUT_SECONDS": "5",
                "NARWHAL_STAGE_FLEET_INVENTORY_TIMEOUT_SECONDS": "7",
            },
            7.0,
            id="this-stage",
        ),
    ],
)
def test_stage_limit_reads_the_stage_then_the_global_override(env, limit):
    assert stage_limit(env, "fleet-inventory") == limit


@pytest.mark.parametrize("value", ["soon", "0", "inf", "nan"])
def test_stage_limit_refuses_an_override_that_is_not_a_finite_positive_number(value):
    with pytest.raises(ValueError, match="NARWHAL_STAGE_ACCESS_TIMEOUT_SECONDS"):
        stage_limit({"NARWHAL_STAGE_ACCESS_TIMEOUT_SECONDS": value}, "access")


def test_remote_errors_name_the_host_operation_and_log():
    error = RemoteError("node-1", "roles", "copy the role files", Path("node-1.log"), " (exit 2)")
    timeout = RemoteTimeout("node-1", "roles", "copy the role files", Path("node-1.log"), 600.0)

    assert str(error) == "node-1: blocked at copy the role files (exit 2); inspect node-1.log"
    assert timeout.context["budget_seconds"] == 600.0
    assert "600s roles time limit" in str(timeout)


def test_interruptible_sets_the_threads_interruption_for_the_block():
    interruption = Interruption()

    with interruptible(interruption):
        inside = current_interruption()

    assert (inside, current_interruption()) == (interruption, None)


@pytest.mark.parametrize(
    ("value", "match"), [("0", "must be finite and positive"), ("inf", "must be finite")]
)
def test_seconds_refuses_a_value_that_is_not_finite_and_positive(monkeypatch, value, match):
    monkeypatch.setenv("NARWHAL_TEST_SECONDS", value)

    with pytest.raises(ValueError, match=f"NARWHAL_TEST_SECONDS {match}"):
        stages.seconds("NARWHAL_TEST_SECONDS", 1.0)


def test_seconds_returns_the_default_without_the_variable(monkeypatch):
    monkeypatch.delenv("NARWHAL_TEST_SECONDS", raising=False)

    assert stages.seconds("NARWHAL_TEST_SECONDS", 2.5) == 2.5


def test_seconds_reads_a_given_environment_in_place_of_the_process_environment(monkeypatch):
    monkeypatch.setenv("NARWHAL_TEST_SECONDS", "9")

    assert stages.seconds("NARWHAL_TEST_SECONDS", 2.5, {"NARWHAL_TEST_SECONDS": "4"}) == 4.0
    assert stages.seconds("NARWHAL_TEST_SECONDS", 2.5, {}) == 2.5


def test_write_evidence_keeps_the_record_private(tmp_path):
    stages.write_evidence(tmp_path / "e.json", {"status": "running"})

    assert json.loads((tmp_path / "e.json").read_text()) == {"status": "running"}
    assert stat.S_IMODE((tmp_path / "e.json").stat().st_mode) == 0o600


def test_stage_timeout_names_the_stage_budget_and_evidence():
    context = {"budget_seconds": 2.0, "evidence": "e.json", "recovery": "run status"}

    assert str(stages.StageTimeout("profile", context)) == (
        "profile exhausted 2s; inspect e.json; run status"
    )


def test_cancellation_turns_sigterm_into_an_interrupt_and_restores_the_handler():
    before = signal.getsignal(signal.SIGTERM)

    with pytest.raises(KeyboardInterrupt), stages.cancellation():
        signal.raise_signal(signal.SIGTERM)

    assert signal.getsignal(signal.SIGTERM) == before


def test_cancellation_leaves_signals_alone_outside_the_main_thread():
    found = []

    def body():
        with stages.cancellation():
            found.append(signal.getsignal(signal.SIGTERM))

    thread = threading.Thread(target=body)
    thread.start()
    thread.join()

    assert found == [signal.getsignal(signal.SIGTERM)]


def test_recover_marks_helpers_of_an_earlier_boot_recovered(tmp_path):
    evidence = tmp_path / "x.stage.json"
    evidence.write_text(json.dumps({"pid": 4242, "boot_id": "earlier", "processes": {"4242": 1}}))

    cleanup = stages.recover(evidence)

    assert cleanup == {"surviving_processes": {}}
    assert json.loads(evidence.read_text())["status"] == "recovered"


@pytest.mark.slow
@pytest.mark.parametrize(("retain", "code"), [(False, 3), (True, 0)])
def test_run_returns_the_commands_exit_status_and_output(tmp_path, retain, code):
    result = stages.run(
        [sys.executable, "-c", f"print('ready'); raise SystemExit({code})"],
        stage="profile",
        log=tmp_path / "command.log",
        retain_descendants=retain,
    )

    assert (result.returncode, result.stdout) == (code, "ready\n")
    assert "ready" in (tmp_path / "command.log").read_text()


@pytest.mark.slow
def test_run_stops_a_command_that_exhausts_its_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("NARWHAL_STAGE_PROFILE_TIMEOUT_SECONDS", "0.2")

    with pytest.raises(stages.StageTimeout, match=r"profile exhausted 0\.2s") as raised:
        stages.run(SLEEP, stage="profile", log=tmp_path / "command.log")

    evidence = json.loads(Path(raised.value.context["evidence"]).read_text())
    assert evidence["status"] == "timeout"
    assert evidence["cleanup"]["surviving_processes"] == {}


@pytest.mark.slow
def test_run_takes_its_budget_from_a_given_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("NARWHAL_STAGE_PROFILE_TIMEOUT_SECONDS", "60")

    with pytest.raises(stages.StageTimeout, match=r"profile exhausted 0\.2s"):
        stages.run(
            SLEEP,
            stage="profile",
            log=tmp_path / "command.log",
            environ={"NARWHAL_STAGE_TIMEOUT_SECONDS": "0.2"},
        )


def test_run_with_a_timeout_does_not_read_the_time_limit_variables(tmp_path, monkeypatch):
    monkeypatch.setenv("NARWHAL_STAGE_TIMEOUT_SECONDS", "soon")

    result = stages.run(["true"], stage="profile", log=tmp_path / "command.log", timeout=30)

    assert result.returncode == 0


def test_run_refuses_a_timeout_that_is_not_positive(tmp_path):
    with pytest.raises(ValueError, match="stage timeout must be finite and positive"):
        stages.run(["true"], stage="profile", log=tmp_path / "command.log", timeout=0)


@pytest.mark.slow
def test_cancel_stops_a_child_session_and_records_it(tmp_path):
    child = subprocess.Popen(SLEEP, start_new_session=True)

    cleanup = stages.cancel(child, stage="router-start", evidence=tmp_path / "e.stage.json")

    assert child.wait(timeout=1) == -signal.SIGTERM
    assert cleanup["surviving_processes"] == {}
    assert json.loads((tmp_path / "e.stage.json").read_text())["status"] == "cancelled"
