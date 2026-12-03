"""Tests for the live probes, router URLs and published status of the router stages."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment.pipeline.runner.contract import Unobserved
from narwhal.runtime.kubernetes_api import CONFIG_MAP, POD


def running_pod(name, container, container_id="containerd://c1", ready=True):
    """Pod with one running container."""
    state = {"running": {"startedAt": "2026-01-01T00:00:00Z"}}
    found = {
        "name": container,
        "containerID": container_id,
        "imageID": "i1",
        "ready": ready,
        "state": state,
    }
    return {"metadata": {"name": name}, "status": {"containerStatuses": [found]}}


def identity(api, name, **fields):
    """Identity recorded for the running container of a stored pod."""
    uid = api.get(POD, name)["metadata"]["uid"]
    return {
        "pod_uid": uid,
        "container_id": "c1",
        "image_id": "i1",
        "started_at": "2026-01-01T00:00:00Z",
        **fields,
    }


def test_routers_running_holds_the_recorded_routers_while_they_run(deployment, api):
    for name in ("router-0", "router-1"):
        api.put(POD, running_pod(name, "router"))
    recorded = {name: identity(api, name) for name in ("router-0", "router-1")}

    assert deployment.routers.routers_running("", recorded) == recorded

    api.put(POD, running_pod("router-1", "router", ready=False))
    assert deployment.routers.routers_running("", recorded) is None


@pytest.mark.parametrize(
    ("probe", "container"), [("engine_running", "engine"), ("sidecar_running", "attestation")]
)
def test_an_engine_probe_holds_the_record_while_its_container_runs(
    deployment, api, probe, container
):
    api.put(POD, running_pod("engine-1", container))
    recorded = {"pod": "engine-1", **identity(api, "engine-1")}
    check = getattr(deployment.engine_stages, probe)

    assert check("engine-1", recorded) == recorded

    api.put(POD, running_pod("engine-1", container, container_id="containerd://c2"))
    assert (
        check("engine-1", {**recorded, "pod_uid": api.get(POD, "engine-1")["metadata"]["uid"]})
        is None
    )
    assert check("engine-1", recorded) is None


def test_link_now_of_a_dry_deployment_observes_nothing(make_deployment):
    assert isinstance(make_deployment(dry=True).routers.link_now("edge", {"a": 1}), Unobserved)


def test_router_urls_name_each_router_pod(deployment):
    assert deployment.routers.router_urls() == [
        f"http://router-{n}.routers.narwhal.svc.cluster.local:8000" for n in (0, 1)
    ]


def test_publish_sidecar_targets_lists_each_attestation_sidecar_once(deployment, api):
    assert deployment.routers.publish_sidecar_targets() == [
        "engine-1.engines.narwhal.svc:9001",
        "engine-2.engines.narwhal.svc:9002",
    ]
    deployment.routers.publish_sidecar_targets()

    assert [w for w in api.writes if w[2] == "sidecar-targets"] == [
        ("apply", "ConfigMap", "sidecar-targets")
    ]


def test_publish_deployment_status_writes_the_run_status_for_the_routers(accessed, api):
    api.writes.clear()

    found = accessed.routers.publish_deployment_status("fleet")
    accessed.routers.publish_deployment_status("fleet")

    local = json.loads((accessed.directory / "deployment-status.json").read_text())
    assert local == found
    assert (
        json.loads(next(iter(api.get(CONFIG_MAP, "deployment-status")["data"].values()))) == found
    )
    assert api.writes == [("apply", "ConfigMap", "deployment-status")]


def test_publish_deployment_status_waits_for_a_run_record(deployment):
    assert deployment.routers.publish_deployment_status("fleet") is None
