"""Test how gate Jobs start, get adopted, finish and return their files."""

from __future__ import annotations

import pytest

from narwhal.deployment.kubernetes import jobs
from narwhal.deployment.kubernetes import objects as kubernetes_objects
from narwhal.deployment.kubernetes.cluster import ApiCluster
from narwhal.deployment.kubernetes.placement import NodeLost
from narwhal.deployment.kubernetes.target.contexts import LiveContext
from narwhal.deployment.kubernetes.target.job_shell import JobShell
from narwhal.deployment.pipeline.runner.contract import Interrupted
from narwhal.deployment.pipeline.stages import StageTimeout
from narwhal.runtime.kubernetes_api import (
    JOB,
    NODE,
    Conflict,
    KubernetesError,
    LogTooLarge,
    OutcomeUnknown,
    Unavailable,
)

from .conftest import OWNER, gate_log

GATE = jobs.Gate("preflight", "check", ["true"])


@pytest.fixture
def live(accessed):
    """Live check context in the run directory of `accessed`."""
    return LiveContext(accessed.directory)


@pytest.fixture
def cluster(api):
    """Cluster client over the fake API."""
    return ApiCluster(api)  # type: ignore[arg-type]


def job_document(deployment, name="gate-job", command=("true",)):
    """Build the fleet's gate Job `name` running `command`."""
    gate = jobs.Gate("preflight", "check", list(command))
    job = deployment.gates.gate_job_at(gate, name, f"deploy/{name}", None)
    return jobs.stamp(kubernetes_objects.job(deployment.fleet(), job), None)


def test_a_gate_returns_the_files_its_log_carries(accessed, api, live):
    api.run_job = lambda job: ("Complete", gate_log({"out.json": b"{}"}, before="checking"))

    result = accessed.gates.gate(live, GATE)

    assert result.files == {"out.json": b"{}"}
    assert (live.directory / "out.json").read_bytes() == b"{}"
    assert result.log.read_text().startswith("checking")
    assert api.list(JOB).items == []


@pytest.mark.parametrize(
    ("job", "error", "named"),
    [
        pytest.param(
            ("Failed", "narwhal-check: the GPU is busy\n"),
            jobs.GateFailed,
            "the GPU is busy",
            id="failed",
        ),
        pytest.param(("Failed:DeadlineExceeded", ""), jobs.GateFailed, "time limit", id="deadline"),
        pytest.param(("Failed", "", {"reason": "Evicted"}), Interrupted, "Evicted", id="evicted"),
        pytest.param(
            ("Failed", "", {"reason": "OutOfgpu"}), jobs.GateFailed, "OutOfgpu", id="refused"
        ),
        pytest.param(
            ("Complete", "no manifest\n"), jobs.GateOutputError, "no manifest", id="no-manifest"
        ),
    ],
)
def test_a_gate_that_ends_badly_fails_with_its_cause(accessed, api, live, job, error, named):
    api.run_job = lambda document: job

    with pytest.raises(error, match=named):
        accessed.gates.gate(live, GATE)


def test_a_gate_that_outlasts_its_stage_limit_ends_the_attempt(accessed, api, live, clock):
    api.run_job = None
    accessed.limits.current = jobs.Limit("preflight", 10.0, clock() + 10.0, live.directory)

    with pytest.raises(StageTimeout, match="preflight"):
        accessed.gates.gate(live, GATE)


def test_a_gate_on_a_lost_node_is_interrupted(accessed, api, live):
    api.run_job = None
    api.put(
        NODE,
        {
            "metadata": {"name": "gpu-b"},
            "status": {"conditions": [{"type": "Ready", "status": "False"}]},
        },
    )

    with pytest.raises(NodeLost, match="gpu-b"):
        accessed.gates.gate(live, jobs.Gate("preflight", "check", ["true"], node="gpu-b"))

    assert api.list(JOB).items == []


def test_create_job_refuses_a_job_another_owner_holds(deployment, api, cluster):
    api.put(JOB, {"metadata": {"name": "gate-job"}})

    with pytest.raises(ValueError, match="another owner"):
        deployment.gates.create_job(cluster, job_document(deployment))


def test_create_job_adopts_the_job_this_attempt_recorded(deployment, api, cluster):
    document = job_document(deployment)
    uid = api.put(JOB, document)["metadata"]["uid"]

    assert deployment.gates.create_job(cluster, document, recorded=uid) is True
    assert deployment.gates.replaced("gate-job", api.get(JOB, "gate-job")) == ""


def test_create_job_refuses_a_job_made_again_under_the_name(deployment, api, cluster):
    document = job_document(deployment)
    api.put(JOB, document)

    with pytest.raises(jobs.JobReplaced, match="was replaced"):
        deployment.gates.create_job(cluster, document, recorded="an-earlier-uid")


@pytest.mark.parametrize(
    "found",
    [
        pytest.param(lambda d: job_document(d, command=("false",)), id="another-gate"),
        pytest.param(job_document, id="unrecorded"),
    ],
)
def test_create_job_replaces_a_job_it_cannot_adopt(deployment, api, cluster, found):
    old = api.put(JOB, found(deployment))

    assert deployment.gates.create_job(cluster, job_document(deployment)) is False

    assert api.get(JOB, "gate-job")["metadata"]["uid"] != old["metadata"]["uid"]
    assert api.deleted("Job") == ["gate-job"]


def test_create_job_tries_again_after_a_lost_create(deployment, api, cluster):
    api.fail("create", "Job", OutcomeUnknown(0, "Timeout", "no answer"))

    assert deployment.gates.create_job(cluster, job_document(deployment)) is False
    assert api.get(JOB, "gate-job") is not None


def test_create_job_raises_a_conflict_of_a_job_already_gone(deployment, api, cluster):
    api.fail("create", "Job", Conflict(409, "AlreadyExists", "exists"))

    with pytest.raises(Conflict):
        deployment.gates.create_job(cluster, job_document(deployment))


def previous(names, uids=None):
    """Build the record entry of an interrupted attempt with Jobs `names`."""
    return {
        "stage": "preflight",
        "instance": "",
        "attempt": 1,
        "jobs": names,
        "job_uids": uids or {},
    }


def test_adopt_resumes_an_attempt_whose_job_runs(deployment, api):
    api.put(JOB, {"metadata": {"name": "gate-job", "ownerReferences": [OWNER]}})

    assert deployment.gates.adopt(previous(["gate-job", "gone-job"])) is True
    assert deployment.gates.adopt(previous(["gone-job"])) is False


def test_adopt_starts_again_after_a_finished_job_with_no_pod(deployment, api):
    finished = {"conditions": [{"type": "Complete", "status": "True"}]}
    api.put(JOB, {"metadata": {"name": "gate-job", "ownerReferences": [OWNER]}, "status": finished})

    assert deployment.gates.adopt(previous(["gate-job"])) is False


def test_adopt_refuses_a_recorded_job_another_owner_holds(deployment, api):
    api.put(JOB, {"metadata": {"name": "gate-job"}})

    with pytest.raises(ValueError, match="gate-job"):
        deployment.gates.adopt(previous(["gate-job"]))


@pytest.mark.parametrize(
    ("errors", "raised"),
    [
        pytest.param(
            [LogTooLarge(0, "LogTooLarge", "large")], jobs.GateOutputError, id="too-large"
        ),
        pytest.param(
            [KubernetesError(500, "InternalError", "down")] * 5, Interrupted, id="unreadable"
        ),
    ],
)
def test_job_log_fails_for_a_log_it_cannot_read(accessed, api, live, errors, raised):
    api.fail("log", "Pod", *errors)

    with pytest.raises(raised):
        accessed.gates.gate(live, GATE)


def test_a_gate_waits_out_a_short_api_outage(accessed, api, live):
    outage = [Unavailable(503, "ServiceUnavailable", "restarting")] * 3
    api.run_job = lambda job: (
        api.fail("get", "Job", *outage) or ("Complete", gate_log({"out.json": b"{}"}))
    )

    assert accessed.gates.gate(live, GATE).files == {"out.json": b"{}"}


def test_a_long_api_outage_interrupts_the_gate(accessed, api, live):
    outage = [Unavailable(503, "ServiceUnavailable", "down")] * 200
    api.run_job = lambda job: api.fail("get", "Job", *outage) or ("Complete", gate_log({}))

    with pytest.raises(Interrupted, match="unavailable"):
        accessed.gates.gate(live, GATE)


def test_a_job_shell_runs_a_host_script_in_a_gate_on_its_node(accessed, api):
    api.run_job = lambda job: ("Complete", "narwhal-host: ready\n")
    shell = JobShell(accessed, None, files={"probe.sh": b"true"})

    output = shell.run(accessed.nodes.hosts()[0], "fabric-edge", "probe", "sh probe.sh")

    assert output == "narwhal-host: ready\n"
    created = [name for verb, kind, name in api.writes if (verb, kind) == ("create", "Job")]
    assert [name for name in created if name.startswith("fabric-probe")] != []
