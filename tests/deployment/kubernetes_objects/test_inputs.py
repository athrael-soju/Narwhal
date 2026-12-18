"""Tests for the validation of the Kubernetes run inputs."""

from __future__ import annotations

import pytest

from narwhal.deployment.kubernetes import inputs
from narwhal.deployment.spec import router_settings
from narwhal.deployment.spec.inputs import InputError

REVISION = "0123456789abcdef0123456789abcdef01234567"


def problems(env: dict[str, str | None]) -> list[str]:
    """Problems reported by inputs for an environment."""
    with pytest.raises(InputError) as error:
        inputs.inputs({name: value for name, value in env.items() if value is not None})
    return list(error.value.problems)


def test_inputs_returns_a_digest_for_every_input_fact(env):
    found = inputs.inputs(env)

    assert {"cluster", "discovery", "router", "credential", "revision", "model"} <= set(found)
    assert found["revision"].source == "the installed package"


def test_a_router_setting_changes_only_the_router_digest(env):
    before = inputs.inputs(env)

    after = inputs.inputs({**env, "NARWHAL_KUBERNETES_ROUTERS": '{"size": "2Gi"}'})

    changed = {name for name in after if after[name].digest != before[name].digest}
    assert changed == {"router"}


@pytest.mark.parametrize(("on", "facts"), [(True, {"slo", "profiling"}), (False, {"slo"})])
def test_prefill_on_decode_changes_profiling_digest(env, on, facts):
    before = inputs.inputs(env)

    after = inputs.inputs({**env, **router_settings.env({"serving": {"prefillOnDecode": on}})})

    assert {name for name in after if after[name].digest != before[name].digest} == facts


def test_inputs_accepts_engines_placed_on_named_nodes(env, placed):
    found, unplaced = inputs.inputs(placed), inputs.inputs(env)

    assert found.keys() == unplaced.keys()
    assert any(found[name].digest != unplaced[name].digest for name in found)


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        ({"NARWHAL_KUBERNETES_NAMESPACE": None}, "NARWHAL_KUBERNETES_NAMESPACE"),
        ({"NARWHAL_KUBERNETES_FLEET_UID": "x"}, "NARWHAL_KUBERNETES_FLEET_UID"),
        ({"NARWHAL_KUBERNETES_HAPROXY_IMAGE": "haproxy:3.4"}, "HAProxy image"),
        ({"NARWHAL_KUBERNETES_SERVICE_ACCOUNT": None}, "ServiceAccount"),
        ({"NARWHAL_KUBERNETES_ROUTERS": "[1]"}, "NARWHAL_KUBERNETES_ROUTERS"),
        ({"NARWHAL_KUBERNETES_ROUTERS": '{"storageClassName": "f"}'}, "spec.routers.size"),
        ({"NARWHAL_ROUTER_TOKEN": "t"}, "NARWHAL_ROUTER_TOKEN"),
        ({"NARWHAL_ENGINE_KEY": "k"}, "NARWHAL_ENGINE_KEY"),
        ({"NARWHAL_KUBERNETES_CONTROL_TOKEN_SECRET": "token"}, "spec.controlTokenSecret"),
        ({"NARWHAL_KUBERNETES_CONTROL_TOKEN_SECRET": "narwhal-engine-key/key"}, "apiKeySecret"),
        ({"NARWHAL_KUBERNETES_MODEL_TOKEN_SECRET": "bad"}, "tokenSecret"),
        ({"NARWHAL_KUBERNETES_MODEL_TOKEN_SECRET": "hub/token"}, "tokenSecret needs a source"),
        ({"NARWHAL_KUBERNETES_NODE_COUNT": "0"}, "nodeCount"),
        ({"NARWHAL_KUBERNETES_NODE_SELECTOR": '{"bad key": "x"}'}, "nodeSelector"),
        ({"NARWHAL_KUBERNETES_NODE_SELECTOR": "[]"}, "NARWHAL_KUBERNETES_NODE_SELECTOR"),
        ({"NARWHAL_ENGINE_IMAGE": None}, "spec.engines.image"),
        ({"NARWHAL_ENGINE_IMAGE": "engine:1"}, "NARWHAL_ENGINE_IMAGE"),
        ({"NARWHAL_KUBERNETES_MODEL_VOLUME": None}, "NARWHAL_KUBERNETES_MODEL_VOLUME"),
        ({"NARWHAL_KUBERNETES_MODEL_VOLUME": '{"hostPath": {"path": "/m"}}'}, "hostPath"),
        ({"NARWHAL_KUBERNETES_STATE_CLAIM": None}, "NARWHAL_KUBERNETES_STATE_CLAIM"),
        ({"NARWHAL_ENGINE_MODEL_NAME": None}, "NARWHAL_ENGINE_MODEL_NAME"),
        ({"NARWHAL_MODEL_SOURCE": "/srv/model"}, "hf:// or s3://"),
        (
            {"NARWHAL_MODEL_SOURCE": "hf://org/m", "NARWHAL_MODEL_SOURCE_REVISION": REVISION},
            "treeSha256",
        ),
        (
            {"NARWHAL_ENGINE_BACKEND": "sglang", "NARWHAL_KUBERNETES_API_KEY_SECRET": None},
            "spec.engines.apiKeySecret: SGLang",
        ),
    ],
    ids=[
        "namespace",
        "uid",
        "haproxy-tag",
        "account",
        "routers-object",
        "router-claim-size",
        "router-token-variable",
        "engine-key-variable",
        "token-secret-form",
        "token-shares-engine-key",
        "model-token-form",
        "model-token-without-source",
        "node-count",
        "node-selector-key",
        "node-selector-object",
        "engine-image-unset",
        "engine-image-tag",
        "model-volume-unset",
        "model-volume-policy",
        "state-claim",
        "model-name",
        "fetch-from-path",
        "fetch-without-tree",
        "sglang-without-engine-key",
    ],
)
def test_inputs_names_each_input_the_controller_refuses(env, change, cause):
    assert any(cause in problem for problem in problems({**env, **change}))


def test_inputs_records_the_tree_digest_of_a_fetched_model(env):
    fetch = {
        "NARWHAL_MODEL_SOURCE": "hf://org/m",
        "NARWHAL_MODEL_SOURCE_REVISION": REVISION,
        "NARWHAL_MODEL_TREE_SHA256": "a" * 64,
    }

    found = inputs.inputs({**env, **fetch})

    assert found["model"].digest != inputs.inputs(env)["model"].digest


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        ({"NARWHAL_KUBERNETES_NODE_COUNT": "2"}, "leave out nodeCount"),
        ({"NARWHAL_NODE_2_KUBERNETES_NODE": None}, "at least two"),
        (
            {"NARWHAL_NODE_3_KUBERNETES_NODE": "gpu-c", "NARWHAL_NODE_2_KUBERNETES_NODE": None},
            "gap",
        ),
        ({"NARWHAL_NODE_2_KUBERNETES_NODE": "GPU_B"}, "NARWHAL_NODE_2_KUBERNETES_NODE"),
        ({"NARWHAL_NODE_2_URL": None}, "NARWHAL_NODE_2_URL"),
        ({"NARWHAL_TRANSFER_TRANSPORT": "ucx_rdma"}, "NARWHAL_KUBERNETES_RDMA_RESOURCE"),
    ],
    ids=["count-and-nodes", "one-node", "gap", "node-name", "url", "rdma-resource"],
)
def test_inputs_names_each_problem_of_named_engine_nodes(placed, change, cause):
    assert any(cause in problem for problem in problems({**placed, **change}))


PORTS = {
    "NARWHAL_ENGINE_PORT": "8000",
    "NARWHAL_ATTEST_PORT": "8010",
    "NARWHAL_KV_SIDE_CHANNEL_PORT": "5600",
    "NARWHAL_UCX_TCP_PORT_RANGE": "20000-20100",
}


@pytest.mark.parametrize(
    ("change", "nodes", "cause"),
    [
        ({}, {"engine-1": "a", "engine-2": "a"}, "engine-2 and engine-1 run on node a"),
        ({"NARWHAL_ATTEST_PORT": "8000"}, {"engine-1": "a"}, "must differ"),
        ({"NARWHAL_ENGINE_PORT": "20050"}, {"engine-1": "a"}, "UCX TCP port range"),
        ({"NARWHAL_FABRIC_TEST_PORT": "8010"}, {"engine-1": "a"}, "NARWHAL_FABRIC_TEST_PORT"),
        ({"NARWHAL_UCX_TCP_PORT_RANGE": "9-1"}, {"engine-1": "a"}, "LOW-HIGH"),
        ({"NARWHAL_ENGINE_PORT": "70000"}, {"engine-1": "a"}, "NARWHAL_ENGINE_PORT"),
    ],
    ids=["shared-node", "same-port", "in-ucx-range", "test-port", "range", "out-of-range"],
)
def test_port_problems_names_each_port_an_engine_pod_cannot_bind(change, nodes, cause):
    found = inputs.port_problems({**PORTS, **change}, nodes)

    assert any(cause in problem for problem in found)


def test_port_problems_accepts_engines_on_one_node_with_their_own_ports():
    env = {**PORTS, "NARWHAL_NODE_2_ENGINE_PORT": "8100", "NARWHAL_NODE_2_ATTEST_PORT": "8110"}
    env |= {
        "NARWHAL_NODE_2_KV_SIDE_CHANNEL_PORT": "5700",
        "NARWHAL_NODE_2_UCX_TCP_PORT_RANGE": "21000-21100",
    }

    assert inputs.port_problems(env, {"engine-1": "a", "engine-2": "a"}) == []


SGLANG_PORTS = {
    **PORTS,
    "NARWHAL_ENGINE_BACKEND": "sglang",
    "NARWHAL_NODE_1_NCCL_PORT": "5701",
    "NARWHAL_NODE_2_NCCL_PORT": "5702",
    "NARWHAL_NODE_2_ENGINE_PORT": "8100",
    "NARWHAL_NODE_2_ATTEST_PORT": "8110",
    "NARWHAL_NODE_2_KV_SIDE_CHANNEL_PORT": "5610",
    "NARWHAL_NODE_2_UCX_TCP_PORT_RANGE": "21000-21100",
}


def test_port_problems_accepts_sglang_engines_on_one_node_with_their_own_nccl_ports():
    assert inputs.port_problems(SGLANG_PORTS, {"engine-1": "a", "engine-2": "a"}) == []


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        (
            {"NARWHAL_ENGINE_ARGS": '["--nccl-port", "29000"]'},
            "engine-2's NCCL port overlaps engine-1's NCCL port",
        ),
        ({"NARWHAL_NODE_1_NCCL_PORT": "5600"}, "side channel and NCCL ports must differ"),
        ({"NARWHAL_NODE_2_NCCL_PORT": ""}, "NARWHAL_NODE_2_NCCL_PORT"),
    ],
    ids=["shared", "same-engine", "unset"],
)
def test_port_problems_names_an_sglang_nccl_port_an_engine_pod_cannot_bind(change, cause):
    found = inputs.port_problems({**SGLANG_PORTS, **change}, {"engine-1": "a", "engine-2": "a"})

    assert any(cause in problem for problem in found)


@pytest.mark.parametrize(
    ("env", "cause"),
    [
        ({"NARWHAL_TRANSFER_TRANSPORT": "tcp"}, "not ucx_rdma or ucx_tcp"),
        ({"NARWHAL_NODE_2_TRANSFER_TRANSPORT": "ucx_rdma"}, "one NARWHAL_TRANSFER_TRANSPORT"),
    ],
    ids=["unknown", "mixed"],
)
def test_transport_problems_names_a_transport_one_pod_template_cannot_run(env, cause):
    found = inputs.transport_problems(env, {"engine-1": "a", "engine-2": "b"})

    assert any(cause in problem for problem in found)


def test_engine_nodes_orders_the_engines_by_number():
    env = {"NARWHAL_NODE_10_KUBERNETES_NODE": "c", "NARWHAL_NODE_2_KUBERNETES_NODE": "b", "X": "y"}

    assert list(inputs.engine_nodes(env).items()) == [("engine-2", "b"), ("engine-10", "c")]


def test_target_env_points_the_containers_at_the_model_state_and_first_router():
    found = inputs.target_env({})

    assert found["NARWHAL_MODEL_DIR"] == "/model"
    assert found["NARWHAL_RUN_DIR"] == "/narwhal-state"
    assert found["NARWHAL_ROUTER_URL"] == "http://router-0.routers:8000"


@pytest.mark.parametrize(
    ("name", "fact"),
    [
        ("NARWHAL_KUBERNETES_CONTEXT", "cluster"),
        ("NARWHAL_ROUTER_URL", "router"),
        ("NARWHAL_FABRIC_TEST_PORT", "fabric_test"),
        ("NARWHAL_NODE_1_RDMA_GID_INDEX", "fabric_test"),
        ("NARWHAL_STAGE_TIMEOUT_SECONDS", None),
        ("NARWHAL_WITNESS_URL", None),
        ("NARWHAL_GPU_EXPORTER_PORT", None),
        ("HOME", None),
    ],
)
def test_fact_of_names_the_input_fact_of_a_variable(name, fact):
    assert inputs.fact_of(name) == fact


def test_node_choice_returns_the_count_and_selector():
    env = {"NARWHAL_KUBERNETES_NODE_COUNT": "2", "NARWHAL_KUBERNETES_NODE_SELECTOR": '{"gpu": "a"}'}

    assert inputs.node_choice(env) == (2, {"gpu": "a"})
    assert inputs.node_choice({}) == (None, {})


@pytest.mark.parametrize("value", ["{", "[1]", "{}"], ids=["json", "item", "object"])
def test_tolerations_refuses_anything_but_a_list_of_objects(value):
    with pytest.raises(ValueError, match="NARWHAL_KUBERNETES_TOLERATIONS"):
        inputs.tolerations({"NARWHAL_KUBERNETES_TOLERATIONS": value})


def node(name: str, labels: dict | None = None, **allocatable: str) -> dict:
    """Node with labels and allocatable resources."""
    return {
        "metadata": {"name": name, "labels": labels or {}},
        "status": {"allocatable": allocatable},
    }


@pytest.mark.parametrize(
    ("nodes", "resource", "problem"),
    [
        ([node("a", **{"nvidia.com/gpu": "8"}), node("b")], "nvidia.com/gpu", ""),
        ([node("a", **{"nvidia.com/gpu": "0"})], "", ""),
        (
            [node("a", **{"nvidia.com/gpu": "8"}), node("b", **{"amd.com/gpu": "8"})],
            "",
            "amd.com/gpu",
        ),
    ],
    ids=["one", "none", "several"],
)
def test_offered_gpu_finds_the_one_gpu_resource_of_the_nodes(nodes, resource, problem):
    found, why = inputs.offered_gpu(nodes)

    assert found == resource
    assert (problem in why, bool(why)) == (True, bool(problem))


def test_selected_nodes_keeps_the_nodes_with_every_selector_label():
    nodes = [node("a", {"pool": "gpu", "zone": "1"}), node("b", {"pool": "gpu"})]

    kept, skipped = inputs.selected_nodes(nodes, {"pool": "gpu", "zone": "1"})

    assert [found["metadata"]["name"] for found in kept] == ["a"]
    assert "node b" in skipped[0]
    assert inputs.selected_nodes(nodes, {}) == (nodes, [])
