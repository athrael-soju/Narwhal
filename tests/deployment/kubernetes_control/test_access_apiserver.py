"""Tests for the access stage against a Kubernetes API server."""

from __future__ import annotations

import copy
import json

import pytest

from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.kubernetes import rollout
from narwhal.deployment.kubernetes.cluster import ApiCluster
from narwhal.deployment.kubernetes.target.deployment import FLEET, KubernetesDeployment
from narwhal.deployment.pipeline.runner.contract import StageFailed
from narwhal.deployment.spec.fleet_resource.crd import crd
from narwhal.runtime.kubernetes_api import NODE

from .apiserver import api_server, binaries, install_crd
from .conftest import GPU, key_check, ready_node

ENVTEST = binaries()
pytestmark = pytest.mark.skipif(
    ENVTEST is None, reason="no kube-apiserver and etcd; run make envtest"
)


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """API server with the NarwhalFleet CRD, shared by the tests of this module."""
    assert ENVTEST is not None
    with api_server(ENVTEST, tmp_path_factory.mktemp("apiserver")) as running:
        install_crd(running, crd())
        yield running


@pytest.fixture
def client(server):
    """API client in a namespace of the test's own, with only the nodes gpu-a and gpu-b."""
    api = server.job_client(server.namespace(), key_check())
    for node in api.list(NODE).items:
        api.delete(NODE, node["metadata"]["name"])
    for name in ("gpu-a", "gpu-b"):
        put_node(server, api, ready_node(name))
    yield api
    api.close()


def put_node(server, api, node):
    """Create or replace a node with its spec and status, as a kubelet and node controller would.

    A create gets the `node.kubernetes.io/not-ready` taint from admission, which the node
    lifecycle controller removes once the node reports Ready.
    """
    name = node["metadata"]["name"]
    found = api.get(NODE, name) or api.create(NODE, {"metadata": {"name": name}})
    found = api.replace(NODE, {**found, "spec": node.get("spec", {})})
    with server.http() as http:
        http.put(
            f"/api/v1/nodes/{name}/status", json={**found, "status": node["status"]}
        ).raise_for_status()


@pytest.fixture
def fleet(client):
    """Fleet with two engines on named nodes that runs up to access, in the test's namespace."""
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet", "namespace": client.namespace},
        "spec": {
            "engines": {
                "model": {"name": "test-model", "treeSha256": "c" * 64},
                "modelVolume": {"persistentVolumeClaim": {"claimName": "models"}},
                "resources": {"gpu": GPU},
                "nodes": [{"node": "gpu-a"}, {"node": "gpu-b"}],
            },
            "slo": {"ttftS": "2.0", "tpotS": "0.1"},
            "until": "access",
        },
    }


@pytest.fixture
def run_access(client, fleet, settings, tmp_path, clock):
    """Function that stores the fleet, runs the stages up to access and returns the deployment."""

    def run(stored=True):
        if stored:
            found = client.create(FLEET, copy.deepcopy(fleet))
        else:
            absent = {"uid": "00000000-0000-4000-8000-000000000000", "generation": 1}
            found = {**fleet, "metadata": {**fleet["metadata"], **absent}}
        env = rollout.settings_env(found, settings.values)
        directory = tmp_path / "run"
        directory.mkdir(mode=0o700, exist_ok=True)
        deployment = KubernetesDeployment(
            directory, env, cluster=lambda env, logs: ApiCluster(client)
        )
        deployment.clock = clock
        deployment.sleep = clock.sleep
        deployment.lines = []  # type: ignore[attr-defined]
        deployment.announce = deployment.lines.append  # type: ignore[attr-defined]
        deployment.runner().run(k8s_inputs.inputs(env, policy=settings.policy), until="access")
        return deployment

    return run


def failure(run_access, **options):
    """Failure message of an access stage that fails."""
    with pytest.raises(StageFailed) as raised:
        run_access(**options)
    return raised.value.record["failure"]["message"]


def recorded(deployment):
    """Access record written by the passed access stage."""
    return json.loads((deployment.recorded("access") / "access.json").read_text())


def test_access_records_the_fleet_and_each_engine_node(run_access, client):
    found = recorded(run_access())

    assert found["namespace"] == client.namespace
    assert found["gpu_resource"] == GPU
    assert sorted(found["nodes"]) == ["engine-1", "engine-2"]
    assert [entry["node"] for entry in found["inventory"]] == ["gpu-a", "gpu-b"]


def test_access_fails_without_the_fleet(run_access):
    assert "holds no NarwhalFleet fleet" in failure(run_access, stored=False)


@pytest.mark.parametrize(
    ("node", "named"),
    [
        pytest.param(None, "no node gpu-b", id="gone"),
        pytest.param(
            ready_node("gpu-b", gpus="0"), f"node gpu-b of engine-2 offers no {GPU}", id="no-gpu"
        ),
        pytest.param(
            {
                **ready_node("gpu-b"),
                "spec": {"taints": [{"key": "dedicated", "effect": "NoSchedule"}]},
            },
            "dedicated",
            id="taint",
        ),
    ],
)
def test_access_fails_for_a_node_the_engines_cannot_use(run_access, server, client, node, named):
    if node is None:
        client.delete(NODE, "gpu-b")
    else:
        put_node(server, client, node)

    assert named in failure(run_access)


def test_access_takes_the_first_nodes_up_to_the_node_count(run_access, server, client, fleet):
    del fleet["spec"]["engines"]["nodes"]
    fleet["spec"]["engines"]["nodeCount"] = 2
    put_node(server, client, ready_node("gpu-c"))

    deployment = run_access()

    assert [entry["node"] for entry in recorded(deployment)["inventory"]] == ["gpu-a", "gpu-b"]
    assert any("beyond spec.engines.nodeCount" in line for line in deployment.lines)


def test_access_fails_when_no_node_matches_the_node_selector(run_access, fleet):
    del fleet["spec"]["engines"]["nodes"]
    fleet["spec"]["engines"]["nodeSelector"] = {"pool": "gpu"}

    assert "nodeSelector" in failure(run_access)
