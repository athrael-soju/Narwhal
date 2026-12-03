"""Tests for the GPU, ownership and termination checks of native engines."""

from __future__ import annotations

import pytest

from narwhal.deployment.provision.native_engine import (
    group_members,
    own_gpu,
    owns_process,
    start_each,
    terminate,
    validate_native_runs,
)

# The PID is above the Linux limit of 4194304, so no process has it.
ABSENT = {"pid": 4194305, "boot_id": "other-boot", "start_ticks": 1}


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
