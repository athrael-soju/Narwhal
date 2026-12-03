"""Tests for the cluster access through kubectl and the API client."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from narwhal.deployment.kubernetes import cluster
from narwhal.runtime.kubernetes_api import (
    JOB,
    POD,
    Conflict,
    KubernetesError,
    LogTooLarge,
    NotFound,
    OutcomeUnknown,
    Unavailable,
)

ENV = {"NARWHAL_KUBERNETES_NAMESPACE": "narwhal"}


@pytest.fixture
def client(tmp_path) -> cluster.KubectlCluster:
    """Cluster reached through kubectl, with its logs in the test directory."""
    return cluster.KubectlCluster(ENV, tmp_path / "logs")


def test_get_reads_one_object_and_logs_the_call(fp, client, tmp_path):
    argv = ["kubectl", "get", "--namespace", "narwhal", "pods", "engine-1", "--ignore-not-found"]
    fp.register([*argv, "--output", "json"], stdout=json.dumps({"kind": "Pod"}))

    assert client.get(POD, "engine-1") == {"kind": "Pod"}
    [log] = (tmp_path / "logs").iterdir()
    assert log.name == "001-kubectl-get.log"
    assert "kubectl get" in log.read_text()


def test_get_returns_none_for_a_missing_object(fp, client):
    fp.register(["kubectl", "get", fp.any()], stdout="")

    assert client.get(JOB, "gate") is None


def test_a_context_and_kubectl_path_reach_every_call(fp, tmp_path):
    env = {**ENV, "NARWHAL_KUBERNETES_CONTEXT": "lab", "NARWHAL_KUBECTL": "/opt/kubectl"}
    fp.register(["/opt/kubectl", "get", "--context", "lab", "--namespace", "narwhal", fp.any()])

    cluster.KubectlCluster(env, tmp_path).get(POD, "engine-1")

    assert fp.call_count(["/opt/kubectl", "get", "--context", "lab", fp.any()]) == 1


def test_list_selects_by_label_and_types_each_item(fp, client):
    argv = ["kubectl", "get", "--namespace", "narwhal", "jobs.batch", "--output", "json"]
    fp.register([*argv, "--selector", "a=1,b=2"], stdout=json.dumps({"items": [{"metadata": {}}]}))

    found = client.list(JOB, {"b": "2", "a": "1"})

    assert found == [{"apiVersion": "batch/v1", "kind": "Job", "metadata": {}}]


def test_apply_forces_conflicts_as_the_controllers_field_manager(fp, client):
    sent = []
    fp.register(
        [
            "kubectl",
            "apply",
            "--namespace",
            "narwhal",
            "--server-side",
            "--force-conflicts",
            fp.any(),
        ],
        stdin_callable=lambda data: (
            sent.append(json.loads(data)) or {"stdout": data, "stderr": b" "}
        ),
    )

    assert client.apply(POD, {"kind": "Pod"}) == {"kind": "Pod"}
    assert sent == [{"kind": "Pod"}]
    assert fp.call_count([fp.any(), "--field-manager=narwhal-controller", fp.any()]) == 1


def test_create_and_patch_return_the_stored_object(fp, client):
    fp.register(["kubectl", "create", fp.any()], stdout='{"n": 1}')
    fp.register(
        ["kubectl", "patch", "--namespace", "narwhal", "pods", "p", "--type", "json", fp.any()],
        stdout='{"n": 2}',
    )

    assert client.create(POD, {"kind": "Pod"}) == {"n": 1}
    assert client.patch(POD, "p", [{"op": "add", "path": "/x", "value": 1}]) == {"n": 2}


@pytest.mark.parametrize(
    ("stderr", "returncode", "deleted"),
    [("", 0, True), ('Error from server (NotFound): jobs "g" not found', 1, False)],
    ids=["deleted", "gone"],
)
def test_delete_by_uid_sends_the_uid_precondition(fp, client, stderr, returncode, deleted):
    sent = []
    fp.register(
        [
            "kubectl",
            "delete",
            "--namespace",
            "narwhal",
            "--raw",
            "/apis/batch/v1/namespaces/narwhal/jobs/g",
            fp.any(),
        ],
        stdin_callable=lambda data: (
            sent.append(json.loads(data)) or {"stdout": b" ", "stderr": stderr.encode() or b" "}
        ),
        returncode=returncode,
    )

    assert client.delete(JOB, "g", uid="u1") is deleted
    assert sent[0]["preconditions"] == {"uid": "u1"}
    assert sent[0]["propagationPolicy"] == "Background"


@pytest.mark.parametrize(("stdout", "deleted"), [('job.batch "g" deleted', True), ("", False)])
def test_delete_by_name_reports_whether_it_deleted(fp, client, stdout, deleted):
    fp.register(
        ["kubectl", "delete", "--namespace", "narwhal", "jobs.batch", "g", fp.any()], stdout=stdout
    )

    assert client.delete(JOB, "g") is deleted


def test_log_refuses_a_log_over_the_limit(fp, client):
    fp.register(["kubectl", "logs", fp.any()], stdout=b"x" * (cluster.LOG_BYTES + 1))

    with pytest.raises(LogTooLarge, match="engine-1"):
        client.log("engine-1", "engine")


def test_a_failed_call_raises_the_error_its_output_names(fp, client):
    fp.register(
        ["kubectl", "get", fp.any()], stderr="Error from server (Forbidden): no", returncode=1
    )

    with pytest.raises(KubernetesError, match="Forbidden") as error:
        client.get(POD, "p")

    assert error.value.reason == "KubectlFailed"


@pytest.mark.parametrize(
    ("status", "cause", "write", "error"),
    [
        (1, "Error from server (AlreadyExists): exists", True, Conflict),
        (1, "Error from server (Conflict): changed", True, Conflict),
        (1, "Error from server (NotFound): gone", False, NotFound),
        (1, "Unable to connect to the server", False, Unavailable),
        (124, "timed out", True, OutcomeUnknown),
        (1, "", False, KubernetesError),
    ],
    ids=["exists", "conflict", "not-found", "unreachable-read", "timeout-write", "no-output"],
)
def test_kubectl_error_maps_the_reason_kubectl_prints(tmp_path, status, cause, write, error):
    found = cluster.kubectl_error(
        ["kubectl", "get", "pods"], status, cause, tmp_path / "log", write=write
    )

    assert type(found) is error
    assert str(tmp_path / "log") in found.message


class Recorder:
    """Fake cluster whose methods return their own name or raise the error."""

    namespace = "narwhal"

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    def __getattr__(self, name: str):
        def call(*args, **kwargs):
            if self.error is not None:
                raise self.error
            return name

        return call


@pytest.mark.parametrize(
    ("error", "count"),
    [
        (None, 1),
        (NotFound(404, "NotFound", "gone"), 1),
        (Unavailable(0, "Unavailable", "down"), 0),
        (OutcomeUnknown(0, "OutcomeUnknown", "lost"), 0),
    ],
    ids=["answer", "api-error", "unavailable", "outcome-unknown"],
)
def test_answered_counts_each_request_the_api_server_answered(error, count):
    calls = []
    answered = cluster.Answered(Recorder(error), lambda: calls.append(1))
    requests = [
        lambda: answered.get(POD, "p"),
        lambda: answered.list(POD),
        lambda: answered.create(POD, {}),
        lambda: answered.apply(POD, {}),
        lambda: answered.patch(POD, "p", []),
        lambda: answered.delete(POD, "p", uid="u"),
        lambda: answered.log("p", "c"),
    ]

    for request in requests:
        if error is None:
            assert request()
        else:
            with pytest.raises(type(error)):
                request()

    assert len(calls) == count * len(requests)


def test_api_cluster_types_listed_items_and_deletes_in_the_background():
    calls = []
    client = SimpleNamespace(
        namespace="narwhal",
        list=lambda kind, labels=None: SimpleNamespace(items=[{"metadata": {"name": "g"}}]),
        delete=lambda kind, name, **options: calls.append(options) or True,
    )

    api = cluster.ApiCluster(client)

    assert api.list(JOB) == [{"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "g"}}]
    assert api.delete(JOB, "g", uid="u")
    assert calls == [{"propagation": "Background", "uid": "u"}]
