"""Tests for the names, settings and Job documents of gates."""

from __future__ import annotations

import base64
import dataclasses

import pytest

from narwhal.deployment import credential_files as credential_files_module
from narwhal.deployment.kubernetes import objects

from .conftest import ENGINE_IMAGE, MODEL_VOLUME, UID, credential_files, secret_variables


def gate(kind: str = "preflight", **settings) -> objects.GateJob:
    """Gate Job settings of a kind."""
    return objects.GateJob(f"{kind}-0", kind, ["true"], 600, "deploy/r/keep", **settings)


def container(document: dict) -> dict:
    """Container of a Job."""
    return document["spec"]["template"]["spec"]["containers"][0]


def pod(document: dict) -> dict:
    """Pod specification of a Job."""
    return document["spec"]["template"]["spec"]


def variables(document: dict) -> list[str]:
    """Names of the environment variables of a Job."""
    return [item["name"] for item in container(document)["env"]]


def test_job_name_is_the_same_for_one_attempt_and_differs_between_attempts():
    first = objects.job_name("preflight", UID, "preflight", "", 1, 0)

    assert first == objects.job_name("preflight", UID, "preflight", "", 1, 0)
    assert first != objects.job_name("preflight", UID, "preflight", "", 2, 0)
    assert first.startswith("preflight-")


def test_job_name_refuses_an_unknown_gate_kind():
    with pytest.raises(ValueError, match="'backup'"):
        objects.job_name("backup", UID, "preflight", "", 1, 0)


@pytest.mark.parametrize(
    ("kind", "settings", "cause"),
    [
        ("backup", {}, "backup"),
        ("preflight", {"command": []}, "command"),
        ("preflight", {"deadline_seconds": 0}, "time limit"),
        ("preflight", {"keep": "runs/x"}, "runs/x"),
        ("discovery", {}, "node"),
        ("preflight", {"env": {"NARWHAL_GATE_KEEP": "/x"}}, "NARWHAL_GATE_KEEP"),
        ("preflight", {"env": {"1BAD": "x"}}, "1BAD"),
        ("preflight", {"resources": {"nvidia.com/gpu": "two"}}, "nvidia.com/gpu"),
        ("preflight", {"image": "engine:latest"}, "image"),
        ("preflight", {"runtime_class": "Nvidia"}, "runtime class"),
        ("preflight", {"inputs": "In_Puts"}, "inputs ConfigMap"),
        ("preflight", {"model_volume": {"emptyDir": {}}}, "model volume"),
        ("preflight", {"host_network": True}, "host network"),
        ("preflight", {"service_account": True}, "ServiceAccount"),
        ("preflight", {"run": "not a label"}, "run id"),
        ("preflight", {"state": {"runs/x": True}}, "runs/x"),
        ("preflight", {"state": {"deploy/x": "yes"}}, "deploy/x"),
        ("preflight", {"state": {"deploy/x": True}, "image": ENGINE_IMAGE}, "state volume"),
        ("preflight", {"tcp": True}, "TCP"),
        ("preflight", {"model_writes": True}, "model"),
        (
            "model-fetch",
            {"model_writes": True, "model_volume": MODEL_VOLUME, "image": ENGINE_IMAGE},
            "Narwhal image",
        ),
    ],
    ids=[
        "kind",
        "command",
        "deadline",
        "keep",
        "node-kind-without-node",
        "keep-variable",
        "variable-name",
        "quantity",
        "image-tag",
        "runtime-class",
        "inputs-name",
        "model-volume",
        "host-network",
        "service-account",
        "run-label",
        "state-path",
        "state-writes",
        "state-in-other-image",
        "tcp",
        "model-writes-kind",
        "model-writes-image",
    ],
)
def test_gate_job_refuses_settings_the_admission_policy_or_api_refuses(kind, settings, cause):
    fields = {"command": ["true"], "deadline_seconds": 600, "keep": "deploy/r/keep", **settings}

    with pytest.raises(ValueError, match=cause):
        objects.GateJob(f"{kind}-0", kind, **fields)


def test_job_runs_once_within_its_time_limit_and_survives_disruption(fleet):
    document = objects.job(fleet, gate(run="r1"))

    spec = document["spec"]
    assert spec["backoffLimit"] == 0
    assert spec["activeDeadlineSeconds"] == 600
    assert spec["podFailurePolicy"]["rules"][0]["action"] == "Ignore"
    assert pod(document)["restartPolicy"] == "Never"
    assert document["metadata"]["labels"]["narwhal-inference.com/gate"] == "preflight"
    assert document["metadata"]["labels"]["narwhal-inference.com/run"] == "r1"
    assert objects.controlled(fleet.owner, document)


def test_job_in_the_narwhal_image_runs_as_the_fleets_user_without_a_token(fleet):
    document = objects.job(fleet, gate())

    security = pod(document)["securityContext"]
    assert container(document)["image"] == fleet.narwhal_image
    assert (security["runAsUser"], security["runAsGroup"], security["runAsNonRoot"]) == (
        10001,
        10001,
        True,
    )
    assert security["seccompProfile"] == {"type": "RuntimeDefault"}
    assert pod(document)["automountServiceAccountToken"] is False


def test_job_mounts_its_keep_directory_and_each_state_path_as_it_writes_it(fleet):
    document = objects.job(fleet, gate(state={"deploy/r/out": True, "engines/e1": False}))

    mounts = container(document)["volumeMounts"]
    assert mounts[0] == {
        "name": "narwhal-state",
        "mountPath": "/narwhal-keep",
        "subPath": "deploy/r/keep",
    }
    by_path = {mount["subPath"]: mount for mount in mounts[1:] if "subPath" in mount}
    assert by_path["engines/e1"]["readOnly"] is True
    assert by_path["engines/e1"]["mountPath"] == "/narwhal-state/engines/e1"
    assert "readOnly" not in by_path["deploy/r/out"]
    assert pod(document)["volumes"][0]["persistentVolumeClaim"] == {"claimName": "narwhal-state"}


def test_a_job_without_a_keep_directory_keeps_its_output_in_the_pod(fleet):
    kept = objects.GateJob("key-check-0", "key-check", ["true"], 600, "")

    document = objects.job(fleet, kept)

    assert container(document)["volumeMounts"][0] == {
        "name": "narwhal-keep",
        "mountPath": "/narwhal-keep",
    }
    volumes = {volume["name"]: volume for volume in pod(document)["volumes"]}
    assert volumes["narwhal-keep"] == {"emptyDir": {"sizeLimit": "64Mi"}, "name": "narwhal-keep"}
    assert "narwhal-state" not in volumes


def test_a_job_that_only_mounts_state_paths_still_mounts_the_claim(fleet):
    document = objects.job(
        fleet, objects.GateJob("state-0", "state", ["true"], 600, "", state={"deploy/r": True})
    )

    volumes = {volume["name"]: volume for volume in pod(document)["volumes"]}
    assert volumes["narwhal-state"]["persistentVolumeClaim"] == {"claimName": "narwhal-state"}


@pytest.mark.parametrize(
    ("kind", "names"),
    [
        ("preflight", {"NARWHAL_ENGINE_KEY"}),
        ("key-check", {"NARWHAL_ENGINE_KEY", "NARWHAL_ROUTER_TOKEN"}),
        ("router-check", {"NARWHAL_ROUTER_TOKEN"}),
        ("prepare", set()),
        ("model-fetch", {"NARWHAL_MODEL_TOKEN"}),
    ],
)
def test_job_gets_each_credential_its_gate_kind_reads_as_a_file(fleet, kind, names):
    token = objects.ApiKey("NARWHAL_MODEL_TOKEN", "hub-token", "token")

    document = objects.job(dataclasses.replace(fleet, model_token=token), gate(kind))

    assert set(credential_files(pod(document))) == names
    assert variables(document) == ["NARWHAL_GATE_KEEP"]
    loaded = container(document)["command"][: len(credential_files_module.PREFIX)]
    prefix = [part.replace("$", "$$") for part in credential_files_module.PREFIX]
    assert (loaded == prefix) is bool(names)
    assert (credential_files_module.mount() in container(document)["volumeMounts"]) is bool(names)


@pytest.mark.parametrize("kind", objects.GATE_KINDS)
def test_no_job_reads_a_credential_from_a_secret_into_its_environment(fleet, kind):
    token = objects.ApiKey("NARWHAL_MODEL_TOKEN", "hub-token", "token")
    node = "gpu-a" if kind in objects.NODE_KINDS else None
    model = {"model_volume": MODEL_VOLUME, "model_writes": True}
    settings = model if kind in objects.MODEL_WRITE_KINDS else {}

    document = objects.job(
        dataclasses.replace(fleet, model_token=token), gate(kind, node=node, **settings)
    )

    assert secret_variables(pod(document)) == []


def test_job_escapes_kubelet_expansion_in_its_command_and_variables(fleet):
    document = objects.job(
        fleet, objects.GateJob("g", "state", ["echo", "$(HOME)"], 60, "deploy/k", env={"A": "$x"})
    )

    assert container(document)["command"] == ["echo", "$$(HOME)"]
    assert {"name": "A", "value": "$$x"} in container(document)["env"]


@pytest.mark.parametrize(
    ("tcp", "limits", "capabilities"),
    [
        (False, {"rdma/hca": "1"}, {"drop": ["ALL"], "add": ["IPC_LOCK"]}),
        (True, None, {"drop": ["ALL"]}),
    ],
    ids=["rdma", "tcp"],
)
def test_fabric_sample_runs_the_host_image_on_the_host_network(fleet, tcp, limits, capabilities):
    document = objects.job(fleet, gate("fabric-server", node="gpu-a", tcp=tcp))

    found = container(document)
    assert found["image"] == fleet.fabric_image
    assert found.get("resources", {}).get("limits") == limits
    assert found["securityContext"]["capabilities"] == capabilities
    assert pod(document)["hostNetwork"] is True
    assert pod(document)["nodeName"] == "gpu-a"
    assert "runAsUser" not in pod(document)["securityContext"]


def test_fabric_probe_holds_no_locked_memory(fleet):
    document = objects.job(fleet, gate("fabric-probe", node="gpu-a"))

    assert container(document)["resources"] == {"limits": {"rdma/hca": "1"}}
    assert container(document)["securityContext"]["capabilities"] == {"drop": ["ALL"]}


@pytest.mark.parametrize(
    ("change", "job", "cause"),
    [
        ({"fabric_image": None}, gate("fabric-probe", node="n"), "narwhal-host"),
        ({"rdma_resource": None}, gate("fabric-client", node="n"), "RDMA resource"),
        ({"engine_account": None}, gate("sidecar-verify", service_account=True), "ServiceAccount"),
    ],
    ids=["host-image", "rdma", "account"],
)
def test_job_refuses_a_gate_the_fleet_cannot_run(fleet, change, job, cause):
    with pytest.raises(ValueError, match=cause):
        objects.job(dataclasses.replace(fleet, **change), job)


def test_sidecar_verify_runs_as_the_engines_service_account(fleet):
    document = objects.job(fleet, gate("sidecar-verify", service_account=True))

    assert pod(document)["serviceAccountName"] == "narwhal-engine"
    assert pod(document)["automountServiceAccountToken"] is True


def test_a_node_gate_runs_on_its_node_with_the_fleets_tolerations(fleet):
    toleration = {"key": "dedicated", "operator": "Exists"}
    replaced = dataclasses.replace(fleet, tolerations=(toleration,))

    document = objects.job(replaced, gate("discovery", node="gpu-a", runtime_class="nvidia"))

    assert pod(document)["tolerations"] == [toleration]
    assert pod(document)["runtimeClassName"] == "nvidia"


def test_discovery_mounts_the_fleets_model_volume_read_only(fleet):
    document = objects.job(fleet, gate("discovery", node="gpu-a"))

    assert {"name": "model", "mountPath": "/model", "readOnly": True} in container(document)[
        "volumeMounts"
    ]
    assert {"name": "model", **MODEL_VOLUME} in pod(document)["volumes"]


def test_model_fetch_mounts_the_model_volume_writable(fleet):
    document = objects.job(fleet, gate("model-fetch", model_volume=MODEL_VOLUME, model_writes=True))

    assert {"name": "model", "mountPath": "/model"} in container(document)["volumeMounts"]
    assert {"name": "model", "persistentVolumeClaim": {"claimName": "models"}} in pod(document)[
        "volumes"
    ]


def test_inputs_configmap_holds_each_file_and_the_job_mounts_it(fleet):
    job = gate(inputs="preflight-0-in")

    document = objects.inputs(fleet, job, {"b.json": b"{}", "a.txt": b"\x00\x01"})

    assert document["metadata"]["name"] == "preflight-0-in"
    assert base64.b64decode(document["binaryData"]["a.txt"]) == b"\x00\x01"
    mounted = objects.job(fleet, job)
    assert {"name": "narwhal-input", "configMap": {"name": "preflight-0-in"}} in pod(mounted)[
        "volumes"
    ]


@pytest.mark.parametrize(
    ("job", "files", "cause"),
    [
        (gate(), {"a": b""}, "names no inputs"),
        (gate(inputs="in"), {"a/b": b""}, "a/b"),
        (gate(inputs="in"), {"big": b"0" * 800 * 1024}, "1 MiB"),
    ],
    ids=["no-configmap", "key", "size"],
)
def test_inputs_refuses_files_no_configmap_holds(fleet, job, files, cause):
    with pytest.raises(ValueError, match=cause):
        objects.inputs(fleet, job, files)
