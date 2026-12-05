"""Tests for the engine ConfigMaps, Service and StatefulSet."""

from __future__ import annotations

import dataclasses

import pytest

from narwhal.deployment.kubernetes import objects

from .conftest import CREDENTIAL_VARIABLES, ENGINE_IMAGE, MODEL_VOLUME, secret_variables


def by_kind(documents: list[dict]) -> dict[str, dict]:
    """Documents by kind."""
    return {document["kind"]: document for document in documents}


def pod_spec(documents: list[dict]) -> dict:
    """Pod specification of the StatefulSet."""
    return by_kind(documents)["StatefulSet"]["spec"]["template"]["spec"]


def test_engines_returns_the_hook_configmaps_the_service_and_the_statefulset(fleet, engine_values):
    documents = objects.engines(fleet, engine_values)

    assert [(d["kind"], d["metadata"]["name"]) for d in documents] == [
        ("ConfigMap", "narwhal-hooks-1"),
        ("Service", "engines"),
        ("StatefulSet", "engine"),
    ]
    assert all(objects.controlled(fleet.owner, document) for document in documents)
    assert documents[0]["data"] == {"a": "1"}


def test_engine_statefulset_starts_at_engine_1_and_replaces_pods_only_on_delete(
    fleet, engine_values
):
    found = by_kind(objects.engines(fleet, engine_values))
    spec = found["StatefulSet"]["spec"]

    assert spec["replicas"] == 2
    assert spec["ordinals"] == {"start": 1}
    assert spec["updateStrategy"] == {"type": "OnDelete"}
    assert spec["serviceName"] == "engines"
    assert found["Service"]["spec"]["clusterIP"] == "None"
    assert found["Service"]["spec"]["publishNotReadyAddresses"] is True
    assert found["Service"]["spec"]["selector"] == spec["selector"]["matchLabels"]


def test_engine_pod_gets_the_engine_image_gpu_and_hca_limits_and_the_model_volume(
    fleet, engine_values
):
    spec = pod_spec(objects.engines(fleet, engine_values))

    engine = spec["containers"][0]
    assert engine["image"] == ENGINE_IMAGE
    assert spec["initContainers"][0]["image"] == ENGINE_IMAGE
    assert engine["resources"] == {"limits": {"nvidia.com/gpu": "2", "rdma/hca": "1"}}
    assert spec["containers"][1]["image"] == fleet.narwhal_image
    assert {"name": "model", **MODEL_VOLUME} in spec["volumes"]


def test_a_ucx_tcp_engine_pod_requests_no_hca(fleet, engine_values):
    engine_values["rdmaResource"] = None

    spec = pod_spec(objects.engines(fleet, engine_values))

    assert spec["containers"][0]["resources"] == {"limits": {"nvidia.com/gpu": "2"}}


def test_placement_holds_the_engine_pods_at_the_scheduling_gate(fleet, engine_values):
    placement = {"engine-1": "gpu-a", "engine-2": "gpu-b"}

    spec = pod_spec(objects.engines(fleet, engine_values, placement))

    assert spec["schedulingGates"] == [{"name": "narwhal-inference.com/placement"}]


def test_engine_pods_carry_the_fleets_tolerations_after_their_own(fleet, engine_values):
    own = {"key": "nvidia.com/gpu", "operator": "Exists"}
    engine_values["podTemplate"]["tolerations"] = [own]
    toleration = {"key": "dedicated", "operator": "Equal", "value": "inference"}

    spec = pod_spec(
        objects.engines(dataclasses.replace(fleet, tolerations=(toleration,)), engine_values)
    )

    assert spec["tolerations"] == [own, toleration]


@pytest.mark.parametrize(
    ("placement", "cause"),
    [({"engine-1": "gpu-a"}, "engine-2"), ({"engine-1": "gpu-a", "engine-2": "GPU_B"}, "node")],
    ids=["missing-engine", "bad-node"],
)
def test_placement_must_name_a_node_for_every_engine(fleet, engine_values, placement, cause):
    with pytest.raises(ValueError, match=cause):
        objects.engines(fleet, engine_values, placement)


def mount_claim(values: dict) -> None:
    """Add a volume with a claim to the engine pod template."""
    values["podTemplate"]["volumes"].append(
        {"name": "scratch", "persistentVolumeClaim": {"claimName": "scratch"}}
    )


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        (lambda v: v.update(namespace="other"), "namespace other"),
        (lambda v: v.update(sidecarImage="r/n@sha256:" + "9" * 64), "Narwhal image"),
        (lambda v: v.update(serviceName="pods"), "headless Service pods"),
        (lambda v: v.update(rdmaResource="rdma/other"), "rdma/other"),
        (lambda v: v.update(modelVolume={"hostPath": {"path": "/m"}}), "model volume"),
        (mount_claim, "scratch"),
        (lambda v: v["podTemplate"].update(serviceAccountName="default"), "ServiceAccount default"),
        (
            lambda v: v["podTemplate"]["volumes"][-1]["projected"]["sources"][0]["secret"].update(
                name="other-key"
            ),
            "other-key",
        ),
        (
            lambda v: v["podTemplate"]["containers"][0]["env"].append(
                {
                    "name": "VLLM_API_KEY",
                    "valueFrom": {"secretKeyRef": {"name": "narwhal-engine-key", "key": "key"}},
                }
            ),
            "reads VLLM_API_KEY from a Secret into its environment",
        ),
    ],
    ids=[
        "namespace",
        "sidecar-image",
        "service",
        "rdma",
        "model-volume",
        "other-claim",
        "account",
        "api-key",
        "api-key-variable",
    ],
)
def test_engines_refuses_values_prepared_for_another_fleet(fleet, engine_values, change, cause):
    change(engine_values)

    with pytest.raises(ValueError, match=cause):
        objects.engines(fleet, engine_values)


def test_engine_pods_hold_no_credential_in_their_environment(fleet, engine_values):
    spec = pod_spec(objects.engines(fleet, engine_values))

    assert secret_variables(spec) == []


def test_the_credential_check_finds_an_env_from_secret_and_a_credential_value():
    spec = {
        "containers": [
            {
                "envFrom": [{"secretRef": {"name": "keys"}}],
                "env": [{"name": "VLLM_API_KEY", "value": "k"}, {"name": "A", "value": "b"}],
            }
        ]
    }

    assert secret_variables(spec) == ["envFrom keys", "VLLM_API_KEY"]
    assert {"NARWHAL_SGLANG_API_KEY", "NARWHAL_TRTLLM_API_KEY"} <= CREDENTIAL_VARIABLES
