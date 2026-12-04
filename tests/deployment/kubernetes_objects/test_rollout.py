"""Tests for the controller run environment, release images and rollout checks."""

from __future__ import annotations

import copy
import hashlib
import json

import pytest

from narwhal.deployment.kubernetes import rollout

from .conftest import ENGINE_IMAGE, HAPROXY_IMAGE, HOST_IMAGE, NARWHAL_IMAGE, UID

SETTINGS = {"stateClaim": "narwhal-state", "engineServiceAccount": "narwhal-engine"}
NAMES = ("narwhal", "narwhal-host", "haproxy", "prometheus", "grafana", "grafana-image-renderer")


def digest_of(name: str) -> str:
    """Image digest made from the SHA-256 of a name."""
    return "sha256:" + hashlib.sha256(name.encode()).hexdigest()


def image_entry(name: str) -> dict:
    """Release manifest entry of an image."""
    platform = {"manifest": digest_of(name + "m"), "image_id": digest_of(name + "i")}
    found = digest_of(name)
    return {
        "reference": f"registry/{name}@{found}",
        "digest": found,
        "platforms": {"linux/amd64": platform},
    }


def manifest() -> bytes:
    """Release manifest of version 1.2.3 with every image and the vllm engine."""
    return json.dumps(
        {
            "schema": "narwhal.release-manifest",
            "schema_version": 1,
            "version": "1.2.3",
            "images": {name: image_entry(name) for name in NAMES},
            "engines": {"vllm": image_entry("vllm")},
            "charts": {
                "narwhal": {"reference": "oci://registry/narwhal:1.2.3", "digest": digest_of("c")}
            },
        }
    ).encode()


def pinned(fleet_document: dict, data: bytes) -> dict:
    """Fleet that pins the release of the manifest data."""
    found = copy.deepcopy(fleet_document)
    found["metadata"]["uid"] = UID
    sha = hashlib.sha256(data).hexdigest()
    found["spec"]["release"] = {"version": "1.2.3", "manifestSha256": sha}
    return found


def test_settings_env_takes_the_charts_images_and_generated_secrets(fleet_document):
    settings = {
        **SETTINGS,
        "image": NARWHAL_IMAGE,
        "hostImage": HOST_IMAGE,
        "haproxyImage": HAPROXY_IMAGE,
        "engineImages": {"vllm": ENGINE_IMAGE},
        "sidecarUser": 20000,
        "runAsUser": 1000,
        "runAsGroup": 2000,
    }
    fleet_document["metadata"]["uid"] = UID

    env = rollout.settings_env(fleet_document, settings)

    assert env["NARWHAL_KUBERNETES_SIDECAR_IMAGE"] == NARWHAL_IMAGE
    assert env["NARWHAL_KUBERNETES_FABRIC_IMAGE"] == HOST_IMAGE
    assert env["NARWHAL_KUBERNETES_HAPROXY_IMAGE"] == HAPROXY_IMAGE
    assert env["NARWHAL_ENGINE_IMAGE"] == ENGINE_IMAGE
    assert env["NARWHAL_KUBERNETES_CONTROL_TOKEN_SECRET"] == "narwhal-router-token/token"
    assert env["NARWHAL_KUBERNETES_RUN_AS_GROUP"] == "2000"
    assert rollout.generated_secrets(env) == [
        {"name": "narwhal-router-token", "key": "token"},
        {"name": "narwhal-engine-key", "key": "key"},
        {"name": "narwhal-attestation-key", "key": "key"},
    ]


def test_settings_env_takes_the_pinned_releases_images(fleet_document):
    data = manifest()

    env = rollout.settings_env(
        pinned(fleet_document, data), {**SETTINGS, "releaseManifest": data.decode()}
    )

    assert env["NARWHAL_KUBERNETES_HAPROXY_IMAGE"] == image_entry("haproxy")["reference"]
    assert env["NARWHAL_KUBERNETES_FABRIC_IMAGE"] == image_entry("narwhal-host")["reference"]
    assert env["NARWHAL_ENGINE_IMAGE"] == image_entry("vllm")["reference"]


def test_a_named_secret_is_no_generated_secret_and_the_attestation_key_always_is(env):
    named = {**env, "NARWHAL_KUBERNETES_API_KEY_SECRET": "engine-key-v2/key"}

    assert rollout.generated_secrets(named) == [
        {"name": "narwhal-router-token", "key": "token"},
        {"name": "narwhal-attestation-key", "key": "key"},
    ]


@pytest.mark.parametrize(
    ("settings", "cause"),
    [
        ({}, "carries no release manifest"),
        ({"releaseManifest": "{}"}, "spec.release"),
        (
            {"releaseManifest": manifest().decode(), "image": "r/n@" + digest_of("x")},
            "images.narwhal",
        ),
    ],
    ids=["no-manifest", "other-manifest", "chart-image"],
)
def test_release_images_refuses_a_chart_that_does_not_carry_the_pinned_release(
    fleet_document, settings, cause
):
    with pytest.raises(ValueError, match=cause):
        rollout.release_images(pinned(fleet_document, manifest()), settings)


def test_release_images_is_none_for_a_fleet_that_pins_no_release(fleet_document):
    assert rollout.release_images(fleet_document, {}) is None


def test_controller_defaults_keep_the_fleets_own_engine_image():
    env = {"NARWHAL_ENGINE_IMAGE": "own@" + digest_of("own")}

    rollout.controller_defaults(env, {"vllm": ENGINE_IMAGE})

    assert env["NARWHAL_ENGINE_IMAGE"] == "own@" + digest_of("own")


def running(name: str = "engine", started: str = "2026-01-01T00:00:00Z") -> dict:
    """Status of a running container."""
    return {
        "name": name,
        "containerID": "containerd://abc",
        "imageID": "sha256:i",
        "state": {"running": {"startedAt": started}},
    }


def test_container_identity_reads_a_running_container():
    pod = {"status": {"containerStatuses": [running()]}}

    assert rollout.container_identity(pod, "engine") == {
        "container_id": "abc",
        "image_id": "sha256:i",
        "started_at": "2026-01-01T00:00:00Z",
    }
    assert rollout.container_identity(pod, "attestation") is None


def statefulset(generation: int = 2, seen: int = 2, **status) -> dict:
    """StatefulSet with its generation, observed generation and status."""
    return {
        "metadata": {"generation": generation},
        "status": {"observedGeneration": seen, **status},
    }


def router_pod(revision: str = "r2", ready: str = "True", **metadata) -> dict:
    """Router pod on a revision with a Ready condition."""
    meta = {"labels": {"controller-revision-hash": revision}, **metadata}
    return {"metadata": meta, "status": {"conditions": [{"type": "Ready", "status": ready}]}}


ROLLED = {"updateRevision": "r2", "currentRevision": "r2"}


@pytest.mark.parametrize(
    ("found", "pods", "cause"),
    [
        (None, {}, "does not exist"),
        (statefulset(seen=1), {}, "generation 2"),
        (statefulset(updateRevision="r2", currentRevision="r1"), {}, "revision r2"),
        (statefulset(**ROLLED), {"router-0": None}, "pod router-0 does not exist"),
        (statefulset(**ROLLED), {"router-0": router_pod(deletionTimestamp="t")}, "terminating"),
        (statefulset(**ROLLED), {"router-0": router_pod("r1")}, "runs revision r1"),
        (statefulset(**ROLLED), {"router-0": router_pod(ready="False")}, "not Ready"),
        (statefulset(**ROLLED), {"router-0": router_pod()}, ""),
    ],
    ids=["missing", "unseen", "rolling", "no-pod", "terminating", "old-pod", "unready", "rolled"],
)
def test_statefulset_rolled_says_what_the_rollout_waits_for(found, pods, cause):
    result = rollout.statefulset_rolled(found, pods)

    assert (cause in result, bool(result)) == (True, bool(cause))


def deployment(**status) -> dict:
    """Deployment of two replicas with a status."""
    return {
        "metadata": {"generation": 1},
        "spec": {"replicas": 2},
        "status": {"observedGeneration": 1, **status},
    }


@pytest.mark.parametrize(
    ("status", "cause"),
    [
        ({"updatedReplicas": 1}, "1 of 2 pods"),
        ({"updatedReplicas": 2, "replicas": 3}, "1 old pods"),
        ({"updatedReplicas": 2, "replicas": 2, "availableReplicas": 1}, "1 of 2 updated pods"),
        ({"updatedReplicas": 2, "replicas": 2, "availableReplicas": 2}, ""),
    ],
    ids=["updating", "old-pods", "unavailable", "rolled"],
)
def test_deployment_rolled_says_what_the_rollout_waits_for(status, cause):
    result = rollout.deployment_rolled(deployment(**status))

    assert (cause in result, bool(result)) == (True, bool(cause))


def test_deployment_stuck_returns_the_progress_deadline_message():
    progress = {"type": "Progressing", "reason": "ProgressDeadlineExceeded", "message": "slow"}

    assert rollout.deployment_stuck(deployment(conditions=[progress])) == "slow"
    assert rollout.deployment_stuck(None) == ""


def lease(holder: str, acquired: str = "2026-01-01T00:01:00Z") -> dict:
    """Lease with a holder and an acquire time."""
    return {"spec": {"holderIdentity": holder, "acquireTime": acquired}}


ROUTERS = {"router-0": {"started_at": "2026-01-01T00:00:00Z"}}


@pytest.mark.parametrize(
    ("found", "cause"),
    [
        (None, "does not exist"),
        (lease(""), "names no holder"),
        (lease("router-9:1"), "no router pod"),
        (lease("router-0:1", "2025-12-31T00:00:00Z"), "before pod router-0"),
        (lease("router-0:1", "not a time"), "before pod router-0"),
        (lease("router-0:1"), ""),
        (lease("router-0:1", "2026-01-01T00:01:00"), ""),
    ],
    ids=["missing", "no-holder", "other-holder", "stale", "unreadable", "held", "naive-time"],
)
def test_lease_holder_needs_a_router_that_took_the_lease_after_it_started(found, cause):
    result = rollout.lease_holder(found, ROUTERS)

    assert (cause in result, bool(result)) == (True, bool(cause))
