"""Tests for the access and model stages of the Kubernetes target."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.kubernetes import rollout
from narwhal.deployment.kubernetes.controller.settings import Settings
from narwhal.deployment.kubernetes.target.deployment import FLEET
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.pipeline.runner.contract import StageFailed
from narwhal.runtime.kubernetes_api import JOB, NODE

from .conftest import GPU, TREE, gate_log, key_check, ready_node


@pytest.fixture
def run_access(api, fleet, settings, make_deployment):
    """Function that runs the stages up to access and returns the deployment."""

    def run(stored=True):
        if stored:
            api.put(FLEET, fleet)
        env = rollout.settings_env(fleet, settings.values)
        deployment = make_deployment(env=env)
        deployment.runner().run(k8s_inputs.inputs(env, policy=settings.policy), until="access")
        return deployment

    return run


def access_failure(run_access, **options):
    """Failure message of an access stage that fails."""
    with pytest.raises(StageFailed) as raised:
        run_access(**options)
    return raised.value.record["failure"]["message"]


def recorded_access(deployment):
    """Access record written by the passed access stage."""
    return json.loads((deployment.recorded("access") / "access.json").read_text())


def test_access_records_the_fleet_and_each_engine_node(run_access):
    found = recorded_access(run_access())

    assert found["namespace"] == "narwhal"
    assert found["gpu_resource"] == GPU
    assert sorted(found["nodes"]) == ["engine-1", "engine-2"]
    assert [entry["node"] for entry in found["inventory"]] == ["gpu-a", "gpu-b"]


def test_access_fails_without_the_fleet(run_access):
    assert "holds no NarwhalFleet fleet" in access_failure(run_access, stored=False)


def test_access_fails_for_a_fleet_made_again(run_access, api, fleet):
    api.put(FLEET, {**fleet, "metadata": {**fleet["metadata"], "uid": "another"}})

    assert "has uid another" in access_failure(run_access, stored=False)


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
def test_access_fails_for_a_node_the_engines_cannot_use(run_access, api, node, named):
    if node is None:
        api.objects.pop(("nodes", "gpu-b"))
    else:
        api.put(NODE, node)

    assert named in access_failure(run_access)


def test_access_fails_for_a_node_without_the_rdma_resource(run_access, fleet):
    fleet["spec"]["engines"]["resources"]["rdma"] = "rdma.example.com/hca"

    assert "offers no rdma.example.com/hca" in access_failure(run_access)


def test_access_finds_the_gpu_resource_the_named_nodes_offer(run_access, fleet):
    del fleet["spec"]["engines"]["resources"]["gpu"]

    assert recorded_access(run_access())["gpu_resource"] == GPU


@pytest.fixture
def unnamed(api, fleet):
    """Fleet without named engine nodes, in a cluster with a third GPU node."""
    del fleet["spec"]["engines"]["nodes"]
    api.put(NODE, ready_node("gpu-c"))
    return fleet


def test_access_takes_the_first_nodes_up_to_the_node_count(run_access, unnamed):
    unnamed["spec"]["engines"]["nodeCount"] = 2

    deployment = run_access()

    assert [entry["node"] for entry in recorded_access(deployment)["inventory"]] == [
        "gpu-a",
        "gpu-b",
    ]
    assert any("beyond spec.engines.nodeCount" in line for line in deployment.lines)


def test_access_fails_with_fewer_nodes_than_the_node_count(run_access, unnamed):
    unnamed["spec"]["engines"]["nodeCount"] = 4

    assert "nodeCount is 4" in access_failure(run_access)


def test_access_fails_when_no_node_matches_the_node_selector(run_access, unnamed):
    unnamed["spec"]["engines"]["nodeSelector"] = {"pool": "gpu"}

    assert "nodeSelector" in access_failure(run_access)


def staged(index=0):
    """Job outcome of a model-fetch Job that fetched the checkpoint."""
    report = json.dumps({"action": "fetched", "tree_sha256": TREE}).encode()
    return "Complete", gate_log({f"staged-{index}.json": report})


@pytest.fixture
def run_model(api, fleet, settings, make_deployment):
    """Function that runs the stages up to model with the given model-fetch outcomes."""
    fleet["spec"]["engines"]["model"]["fetch"] = {"source": "hf://org/model", "revision": "a" * 40}
    api.put(FLEET, fleet)

    def run(*model_jobs, settings=settings):
        answers = iter(model_jobs)
        api.run_job = lambda job: (
            key_check()(job) if job["metadata"]["name"].startswith("key-check") else next(answers)
        )
        env = rollout.settings_env(fleet, settings.values)
        deployment = make_deployment(env=env)
        deployment.runner().run(k8s_inputs.inputs(env, policy=settings.policy), until="model")
        return deployment

    return run


def model_jobs(api):
    """Names of the model-fetch Jobs created."""
    return [
        name
        for verb, kind, name in api.writes
        if (verb, kind) == ("create", "Job") and name.startswith("model-fetch")
    ]


def test_the_model_stage_fetches_the_checkpoint_in_one_job(run_model, api):
    deployment = run_model(staged())

    assert run_record.read(deployment.directory)["stages"]["model"]["status"] == "passed"
    assert len(model_jobs(api)) == 1
    assert api.list(JOB).items == []


def test_the_model_stage_fetches_into_each_node_of_a_host_path_volume(
    run_model, api, fleet, settings_values
):
    fleet["spec"]["engines"]["modelVolume"] = {"hostPath": {"path": "/models/test"}}
    host_path = {"modelVolumeSources": ["hostPath"], "modelHostPathPrefixes": ["/models"]}

    run_model(staged(0), staged(1), settings=Settings.of({**settings_values, **host_path}))

    assert len(model_jobs(api)) == 2


def test_a_new_release_runs_the_model_stage_again(run_model, api, monkeypatch):
    run_model(staged())
    monkeypatch.setattr(k8s_inputs.provenance, "source_digest", lambda: "sha256:new")

    run_model(staged())

    assert len(model_jobs(api)) == 2


def test_a_new_model_attempt_deletes_the_job_of_the_failed_one(run_model, api):
    with pytest.raises(StageFailed, match="the hub refused the token"):
        run_model(("Failed", "narwhal-model: the hub refused the token\n"))
    [failed] = model_jobs(api)

    run_model(staged())

    assert failed in api.deleted("Job")
