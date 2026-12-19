"""Tests for the GPU, ownership, readiness and termination checks of native engines."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys

import pytest

from narwhal.deployment.provision.native_engine import (
    _wait_ready,
    group_members,
    own_gpu,
    owns_process,
    process_identity,
    start_each,
    terminate,
    validate_native_runs,
)

# The PID is above the Linux limit of 4194304, so no process has it.
ABSENT = {"pid": 4194305, "boot_id": "other-boot", "start_ticks": 1}
LEADER = (
    "import subprocess, sys\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
    "print(child.pid, flush=True)\n"
    "sys.stdin.read()\n"
)


@pytest.fixture
def exited_leader():
    """Identity of a group leader that exited unreaped, and the PID of the child it left running."""
    leader = subprocess.Popen(
        [sys.executable, "-c", LEADER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    child = int(leader.stdout.readline())
    identity = process_identity(leader.pid)
    leader.stdin.close()
    os.waitid(os.P_PID, leader.pid, os.WEXITED | os.WNOWAIT)
    yield identity, child
    with contextlib.suppress(ProcessLookupError):
        os.kill(child, signal.SIGKILL)
    leader.wait()
    leader.stdout.close()


@pytest.mark.parametrize(
    ("selected", "accepted"),
    [("GPU-0a1b-2c3d", True), ("0", False), ("GPU-0,GPU-1", False)],
    ids=["uuid", "index", "two-gpus"],
)
def test_own_gpu_needs_one_gpu_named_by_its_uuid(tmp_path, selected, accepted):
    (tmp_path / "engine.env").write_text(f"CUDA_VISIBLE_DEVICES={selected}\n")
    plan = {"role": "engine-1"}

    if accepted:
        assert own_gpu(tmp_path, plan) == selected
    else:
        with pytest.raises(ValueError, match="engine-1: CUDA_VISIBLE_DEVICES"):
            own_gpu(tmp_path, plan)


def test_a_recorded_process_that_no_longer_runs_is_not_owned():
    assert owns_process(ABSENT) is False
    assert group_members(ABSENT) == {}


def test_terminate_refuses_to_signal_a_group_whose_leader_changed():
    with pytest.raises(ValueError, match="refusing to signal"):
        terminate(ABSENT)


def test_terminate_stops_the_processes_of_a_leader_that_exited(exited_leader):
    identity, child = exited_leader
    assert child in group_members(identity)

    terminate(identity, grace_seconds=2)

    assert group_members(identity) == {}


def test_an_engine_that_exits_before_readiness_ends_its_error_with_its_log(tmp_path, exited_leader):
    log = tmp_path / "startup.log"
    log.write_text("Loading the model\nOSError: Can't load image processor\n")
    plan = {"role": "engine-1", "endpoint": "http://127.0.0.1:9", "backend": "native"}

    with pytest.raises(ValueError, match="native engine exited before readiness") as error:
        _wait_ready(tmp_path, plan, exited_leader[0], 5)

    # A local fleet reports the last line of the error.
    last = str(error.value).splitlines()[-1]
    assert last == f"OSError: Can't load image processor; inspect {log}"


@pytest.mark.parametrize(
    ("start", "match"),
    [
        (lambda tmp_path: start_each([tmp_path], ready_seconds=0), "ready_seconds"),
        (lambda tmp_path: validate_native_runs([]), "one to eight"),
        (lambda tmp_path: validate_native_runs([tmp_path, tmp_path]), "distinct"),
    ],
    ids=["no-wait", "no-runs", "repeated-run"],
)
def test_native_start_refuses_an_invalid_selection_of_runs(tmp_path, start, match):
    with pytest.raises(ValueError, match=match):
        start(tmp_path)
