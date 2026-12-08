"""Tests for the returned files, failure causes and pod states of gate Jobs."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import subprocess
import sys

import pytest

from narwhal.deployment.kubernetes import jobs


def returned(files: dict[str, bytes], manifest: dict | None = None) -> str:
    """Job log that returns the files, with their manifest or the given one."""
    lines = [
        f"narwhal-file {name} {base64.b64encode(data).decode()}" for name, data in files.items()
    ]
    found = {
        name: {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        for name, data in files.items()
    }
    return "\n".join(
        [*lines, "narwhal-manifest " + json.dumps(found if manifest is None else manifest)]
    )


def test_gate_files_returns_each_file_the_manifest_names():
    packed = base64.b64encode(gzip.compress(b"zipped")).decode()
    log = f"narwhal-file-gz b.txt {packed}\n" + returned({"a.json": b"{}"})
    manifest = {
        "a.json": {"sha256": hashlib.sha256(b"{}").hexdigest(), "size": 2},
        "b.txt": {"sha256": hashlib.sha256(b"zipped").hexdigest(), "size": 6},
    }

    assert jobs.gate_files(log + "\nnarwhal-manifest " + json.dumps(manifest)) == {
        "a.json": b"{}",
        "b.txt": b"zipped",
    }


@pytest.mark.parametrize(
    ("log", "cause"),
    [
        ("output only", "no manifest"),
        ("narwhal-manifest {", "no JSON"),
        (returned({}, {"a.json": {"sha256": "0", "size": 1}}), "a.json"),
        (returned({"a.json": b"{}"}, {"a.json": {"sha256": "0" * 64, "size": 2}}), "a.json"),
    ],
    ids=["no-manifest", "truncated-manifest", "missing-file", "other-content"],
)
def test_gate_files_refuses_a_log_that_differs_from_its_manifest(log, cause):
    with pytest.raises(jobs.GateOutputError, match=cause):
        jobs.gate_files(log)


def test_gate_command_unpacks_inputs_and_returns_each_named_file():
    found = jobs.gate_command(
        inputs=True, returns={"report.json": "/tmp/r.json"}, command=["check"]
    )

    assert found[:4] == ["python", "-m", "narwhal.deployment.kubernetes_gate", "run"]
    assert found[found.index("--inputs") + 1] == "/narwhal-input/inputs.tar.gz"
    assert found[found.index("--return") + 1] == "report.json=/tmp/r.json"
    assert found[-2:] == ["--", "check"]


@pytest.mark.parametrize(
    ("output", "cause"),
    [
        (
            "narwhal: the checkpoint differs\nnarwhal-host: sh exited with status 1",
            "the checkpoint differs",
        ),
        ("  FAIL  hca: no counters\n  FAIL  ports: overlap", "hca: no counters; ports: overlap"),
        ("Traceback\nValueError: bad value", "ValueError: bad value"),
        (
            "cp: cannot stat '/x': No such file\nnarwhal: sh exited with status 1",
            "cp: cannot stat '/x': No such file (sh exited with status 1)",
        ),
        ("narwhal: sh exited with status 2", "sh exited with status 2"),
        ("all good", None),
    ],
    ids=["named", "report", "raised", "tool-line", "wrapper", "none"],
)
def test_failure_cause_names_the_most_specific_failure_in_the_log(output, cause):
    assert jobs.failure_cause(output) == cause


def test_failure_cause_redacts_and_shortens_a_tool_line():
    line = "error: token=abcdefabcdefabcdef " + "x" * 400

    found = jobs.failure_cause(f"{line}\nnarwhal: sh exited with status 1")

    assert "abcdefabcdefabcdef" not in found
    assert len(found) <= 300 + len(" (sh exited with status 1)")


def test_output_tail_keeps_the_last_lines_of_the_commands_own_output():
    output = "\n".join(f"line {n}" for n in range(8)) + "\nnarwhal-file a.json e30="

    assert jobs.output_tail(output) == "line 3 | line 4 | line 5 | line 6 | line 7"


def test_gate_json_turns_malformed_json_into_a_gate_failure(tmp_path):
    result = jobs.GateResult("preflight-0", tmp_path / "log", "last words", {}, {})

    with pytest.raises(jobs.GateFailed, match=r"preflight-0.*last words"):
        jobs.gate_json(result, b"{", "report")


@pytest.mark.parametrize(
    ("error", "passes"),
    [
        (jobs.GateFailed("cluster", "Job g", 124, "timed out", "log"), True),
        (jobs.GateFailed("cluster", "Job g", 4, "the Job is gone before it finished", "l"), True),
        (jobs.GateFailed("cluster", "Job g", 1, "rejected", "log"), False),
    ],
    ids=["timeout", "gone", "rejected"],
)
def test_transient_names_failures_that_pass_by_themselves(error, passes):
    assert jobs.transient(error) is passes


@pytest.mark.parametrize(
    ("env", "seconds"),
    [
        ({"NARWHAL_STAGE_FABRIC_EDGE_TIMEOUT_SECONDS": "90"}, 90.0),
        ({"NARWHAL_STAGE_TIMEOUT_SECONDS": "60"}, 60.0),
        ({"NARWHAL_STAGE_FABRIC_EDGE_TIMEOUT_SECONDS": "x"}, None),
        ({}, None),
    ],
    ids=["stage", "default", "malformed", "unset"],
)
def test_stage_seconds_reads_the_stage_limit_before_the_default(env, seconds):
    assert jobs.stage_seconds(env, "fabric-edge") == seconds


def test_kind_of_names_the_api_kind_of_a_fleet_object():
    assert jobs.kind_of({"apiVersion": "batch/v1", "kind": "Job"}).kind == "Job"
    with pytest.raises(ValueError, match="v1 Secret"):
        jobs.kind_of({"apiVersion": "v1", "kind": "Secret"})


def test_on_state_returns_the_volume_path_of_a_container_path():
    assert jobs.on_state("/narwhal-state/deploy/r") == "deploy/r"
    with pytest.raises(ValueError, match="/tmp/x"):
        jobs.on_state("/tmp/x")


def pod(phase: str = "Running", **status) -> dict:
    """Pod in a phase with extra status fields."""
    return {
        "metadata": {"name": "p", "uid": "u"},
        "spec": {"nodeName": "n"},
        "status": {"phase": phase, **status},
    }


def disruption(status: str = "True") -> dict:
    """DisruptionTarget condition of a preempted pod."""
    return {"type": "DisruptionTarget", "status": status, "reason": "PreemptionByScheduler"}


@pytest.mark.parametrize(
    ("found", "cause"),
    [
        (pod(conditions=[disruption()]), "PreemptionByScheduler"),
        (pod("Failed", reason="Evicted", message="memory"), "Evicted: memory"),
        (pod("Failed", reason="OutOfgpu"), None),
        (pod(conditions=[disruption("False")]), None),
    ],
    ids=["condition", "evicted", "kubelet-refusal", "no-disruption"],
)
def test_disrupted_names_why_the_cluster_ended_a_pod(found, cause):
    result = jobs.disrupted(found)

    assert result == cause if cause is None else cause in result


def waiting(reason: str) -> dict:
    """Status of a gate container that waits for a reason."""
    return {"name": "gate", "state": {"waiting": {"reason": reason, "message": "m"}}}


def unscheduled(message: str) -> dict:
    """PodScheduled condition of an unschedulable pod."""
    return {
        "type": "PodScheduled",
        "status": "False",
        "reason": "Unschedulable",
        "message": message,
    }


@pytest.mark.parametrize(
    ("found", "scheduled", "cause"),
    [
        (pod("Failed", reason="OutOfgpu"), False, "refused the pod: OutOfgpu"),
        (pod(containerStatuses=[waiting("InvalidImageName")]), False, "InvalidImageName"),
        (pod(containerStatuses=[waiting("CreateContainerError")]), False, None),
        (pod(conditions=[unscheduled("0/2 nodes")]), True, "no node can schedule"),
        (pod(conditions=[unscheduled("0/2 nodes")]), False, None),
        (pod(conditions=[unscheduled("unbound immediate PersistentVolumeClaims")]), True, None),
    ],
    ids=["kubelet", "image", "passing-cause", "unschedulable", "not-yet", "unbound-claim"],
)
def test_never_runs_names_a_pod_that_cannot_start_by_itself(found, scheduled, cause):
    result = jobs.never_runs(found, scheduled=scheduled)

    assert result == cause if cause is None else cause in result


@pytest.mark.parametrize(
    ("state", "cause"),
    [
        (
            {"lastState": {"terminated": {"exitCode": 1, "message": "a\nHCA differs"}}},
            "HCA differs",
        ),
        ({"state": {"terminated": {"exitCode": 3}}}, "exit 3"),
        ({"state": {"running": {}}}, None),
    ],
    ids=["message", "exit-code", "running"],
)
def test_refused_check_reads_the_runtime_check_container(state, cause):
    found = pod(initContainerStatuses=[{"name": "runtime-check", **state}, {"name": "other"}])

    result = jobs.refused_check(found)

    assert result == cause if cause is None else result.endswith(cause)


def stamped(spec: dict, inputs: dict | None = None) -> dict:
    """Job stamped with the digest of a spec and its inputs."""
    return jobs.stamp({"metadata": {"labels": {"a": "b"}}, "spec": spec}, inputs)


def test_same_gate_compares_the_stamped_digest_of_spec_and_inputs():
    job = stamped({"x": 1}, {"binaryData": {"f": "AA=="}})

    assert jobs.same_gate(stamped({"x": 1}, {"binaryData": {"f": "AA=="}}), job)
    assert not jobs.same_gate(stamped({"x": 1}, {"binaryData": {"f": "AQ=="}}), job)
    assert not jobs.same_gate(stamped({"x": 2}), stamped({"x": 1}))
    assert not jobs.same_gate(job, {"metadata": {}})


@pytest.mark.parametrize(
    ("job", "done"),
    [
        (None, True),
        ({"status": {"conditions": [{"type": "Complete", "status": "True"}]}}, True),
        ({"status": {"conditions": [{"type": "Failed", "status": "True"}]}}, True),
        ({"status": {"conditions": [{"type": "Suspended", "status": "True"}]}}, False),
        ({}, False),
    ],
    ids=["gone", "complete", "failed", "suspended", "running"],
)
def test_finished_is_true_for_an_ended_or_missing_job(job, done):
    assert jobs.finished(job) is done


def test_fresh_removes_each_quoted_output_first():
    assert jobs.fresh("/w d", "a.json", "b") == "rm -f -- '/w d/a.json' '/w d/b'\n"


def test_empty_removes_all_but_the_kept_name_without_following_links(tmp_path):
    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "file").write_text("x")
    attempt = tmp_path / "attempt"
    (attempt / "sub").mkdir(parents=True)
    (attempt / "out.json").write_text("{}")
    (attempt / "link").symlink_to(kept)
    (attempt / "marker.json").write_text("{}")

    jobs.empty(attempt, keep="marker.json")

    assert list(attempt.iterdir()) == [attempt / "marker.json"]
    assert (kept / "file").exists()


def test_name_fields_names_the_fleet_field_of_a_deployment_variable():
    error = ValueError("set NARWHAL_ENGINE_MODEL_NAME", 3)

    jobs.name_fields(error)

    assert error.args == ("set spec.engines.model.name", 3)


def test_the_pod_probe_refuses_an_image_without_the_shell_of_the_credential_loader(tmp_path):
    probe = jobs.POD_PROBE.replace('"/bin/sh"', repr(str(tmp_path / "sh")))

    found = subprocess.run(
        [sys.executable, "-c", probe], input="{}", capture_output=True, text=True
    )

    assert found.returncode != 0
    assert "has no /bin/sh with cat" in found.stderr
