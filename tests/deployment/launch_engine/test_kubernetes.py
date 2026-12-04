"""Tests for the pod manifests of a Kubernetes plan and the check of its pod records."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment import credential_files
from narwhal.deployment.launch_engine import kubernetes
from narwhal.deployment.launch_engine.kubernetes import MANIFESTS, POD_RECORDS
from narwhal.deployment.launch_engine.plan import launch_headers, load
from narwhal.files import digest

from .conftest import ENGINE_IMAGE, HCA, NODE, POD_UID, container_command


def manifests(run):
    """Manifests rendered for a launch directory."""
    return json.loads((run / MANIFESTS).read_text())


def containers(run):
    """Containers of the rendered pod spec, by name."""
    spec = manifests(run)["podSpec"]
    return {c["name"]: c for c in spec["initContainers"] + spec["containers"]}


def test_prepare_renders_the_engine_pod_and_its_config_maps(prepared_kubernetes):
    run = prepared_kubernetes()

    plan = load(run)
    document = manifests(run)
    assert document["plan_sha256"] == digest(run / "launch.json")
    assert [m["metadata"]["name"] for m in document["configMaps"]] == [
        f"{plan['name']}-hooks",
        document["configMaps"][1]["metadata"]["name"],
        f"{plan['name']}-launch",
    ]
    assert document["configMaps"][1]["metadata"]["name"].startswith("narwhal-pod-")
    assert sorted(document["configMaps"][1]["data"]) == [
        "checkpoint.py",
        "inspections.py",
        "pod.py",
        "probe_reader.py",
        "verdict.py",
    ]
    assert list(containers(run)) == ["checkpoint", "runtime-check", "engine", "attestation"]
    assert document["role"]["rules"] == [
        {"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]}
    ]
    assert "model_status_sha256" not in plan
    assert not (run / "cache").exists()


def test_the_engine_pod_requests_its_devices_and_runs_the_plan_arguments(prepared_kubernetes):
    run = prepared_kubernetes()

    plan = load(run)
    engine = containers(run)["engine"]
    assert engine["image"] == ENGINE_IMAGE
    assert engine["resources"] == {"limits": {"nvidia.com/gpu": "1", "rdma.test/hca": "1"}}
    assert engine["securityContext"]["capabilities"]["add"] == ["IPC_LOCK"]
    assert engine["command"][-len(plan["args"]) :] == plan["args"]
    assert engine["command"][6:8] == ["serve", "NARWHAL_ROUTER_TOKEN,VLLM_API_KEY"]
    values = {item["name"]: item.get("value") for item in engine["env"]}
    assert values["NIXL_HOST_IP"] == "$(NARWHAL_POD_IP)"
    assert "CUDA_VISIBLE_DEVICES" not in values
    assert (plan["kubernetes"]["hca"], plan["kubernetes"]["hca_port"]) == (HCA, 1)
    assert plan["attestation_url"] == "http://engine-1.engines.serving.svc:8010/v1/attestation"


def test_the_pod_escapes_dollar_signs_of_launch_values(prepared_kubernetes):
    run = prepared_kubernetes(record_settings={"runtime.environment": {"VLLM_TAG": "a$b"}})

    values = {item["name"]: item.get("value") for item in containers(run)["engine"]["env"]}
    assert values["VLLM_TAG"] == "a$$b"


def credential_volumes(run):
    """Secret items of each credential volume of the rendered pod spec, by volume name."""
    return {
        volume["name"]: [
            {"secret": source["secret"]["name"], **item}
            for source in volume["projected"]["sources"]
            for item in source["secret"]["items"]
        ]
        for volume in manifests(run)["podSpec"]["volumes"]
        if any("secret" in source for source in volume.get("projected", {}).get("sources", []))
    }


def test_the_engine_and_the_sidecar_read_the_api_key_from_a_file_of_its_secret(
    prepared_kubernetes,
):
    run = prepared_kubernetes(
        env_settings={"NARWHAL_KUBERNETES_API_KEY_SECRET": "engine-key/token"}
    )

    pods = containers(run)
    assert credential_volumes(run) == {
        "engine-credentials": [{"secret": "engine-key", "key": "token", "path": "VLLM_API_KEY"}],
        "sidecar-credentials": [
            {"secret": "engine-key", "key": "token", "path": "NARWHAL_ENGINE_KEY"}
        ],
    }
    for name, volume, variable in (
        ("engine", "engine-credentials", "VLLM_API_KEY"),
        ("attestation", "sidecar-credentials", "NARWHAL_ENGINE_KEY"),
    ):
        prefix = [part.replace("$", "$$") for part in credential_files.prefix([variable])]
        assert pods[name]["command"][: len(prefix)] == prefix
        assert credential_files.mount(volume) in pods[name]["volumeMounts"]
    assert pods["attestation"]["securityContext"]["runAsUser"] == 10002


def test_only_the_sidecar_mounts_the_attestation_key_and_signs_with_it(prepared_kubernetes):
    run = prepared_kubernetes()

    spec = manifests(run)["podSpec"]
    [volume] = [v for v in spec["volumes"] if "secret" in v]
    assert volume["secret"]["secretName"] == "narwhal-attestation-key"
    assert volume["secret"]["items"] == [{"key": "key", "path": "key"}]
    mounted = {
        name
        for name, container in containers(run).items()
        if any(mount["name"] == volume["name"] for mount in container["volumeMounts"])
    }
    assert mounted == {"attestation"}
    command = containers(run)["attestation"]["command"]
    assert command[command.index("--key-file") + 1] == "/narwhal-attestation/key"


def test_no_container_of_the_engine_pod_reads_a_secret_into_its_environment(prepared_kubernetes):
    run = prepared_kubernetes(
        env_settings={"NARWHAL_KUBERNETES_API_KEY_SECRET": "engine-key/token"}
    )

    for container in containers(run).values():
        assert all(
            "valueFrom" not in item or "fieldRef" in item["valueFrom"] for item in container["env"]
        )
    assert "engine-key" not in (run / "container.env").read_text()


def test_a_pod_without_an_api_key_mounts_no_credentials(prepared_kubernetes):
    run = prepared_kubernetes()

    assert credential_volumes(run) == {}
    assert containers(run)["engine"]["command"][0] == "python3"


def test_a_kubernetes_plan_takes_the_api_key_from_the_process_environment(
    prepared_kubernetes, monkeypatch
):
    run = prepared_kubernetes(
        env_settings={"NARWHAL_KUBERNETES_API_KEY_SECRET": "engine-key/token"}
    )
    plan = load(run)
    monkeypatch.delenv("NARWHAL_ENGINE_KEY", raising=False)

    with pytest.raises(ValueError, match="NARWHAL_ENGINE_KEY"):
        launch_headers(run, plan)
    monkeypatch.setenv("NARWHAL_ENGINE_KEY", "engine-key")
    assert launch_headers(run, plan) == {"Authorization": "Bearer engine-key"}


def test_a_ucx_tcp_pod_holds_no_hca_and_records_its_interface(prepared_kubernetes, record):
    run = prepared_kubernetes(
        base=record,
        env_settings={"NARWHAL_KUBERNETES_RUNTIME_CLASS": "nvidia"},
    )

    settings = load(run)["kubernetes"]
    assert (settings["rdma_resource"], settings["hca"], settings["net_devices"]) == (
        None,
        None,
        "eth0",
    )
    assert manifests(run)["podSpec"]["runtimeClassName"] == "nvidia"
    assert containers(run)["engine"]["resources"] == {"limits": {"nvidia.com/gpu": "1"}}


def test_a_rocm_pod_runs_without_a_seccomp_filter(prepared_kubernetes, kubernetes_record):
    run = prepared_kubernetes(
        record_settings={
            "gpu_visibility_env": "ROCR_VISIBLE_DEVICES",
            "environment": {"ROCR_VISIBLE_DEVICES": "0"},
        },
        env_settings={"NARWHAL_KUBERNETES_GPU_RESOURCE": "amd.com/gpu"},
    )

    profile = containers(run)["engine"]["securityContext"]["seccompProfile"]
    assert profile == {"type": "Unconfined"}


def test_the_runtime_check_budget_follows_the_stage_timeout(prepared_kubernetes, monkeypatch):
    monkeypatch.setenv("NARWHAL_STAGE_POD_RUNTIME_CHECK_TIMEOUT_SECONDS", "45")

    run = prepared_kubernetes()

    assert container_command(run, "runtime-check")[7] == "45"


@pytest.mark.parametrize(
    ("record_settings", "env_settings", "cause"),
    [
        ({}, {"NARWHAL_ENGINE_IMAGE": "sha256:" + "a" * 64}, "registry digest"),
        ({"shared_device": {"gpu_memory_utilization": 0.4}}, {}, "shared_device"),
        ({"transfer.net_devices": "mlx5_0"}, {}, "<HCA>:<port>"),
        ({}, {"NARWHAL_KUBERNETES_GPU_RESOURCE": "kubernetes.io/gpu"}, "GPU_RESOURCE"),
        ({}, {"NARWHAL_KUBERNETES_RDMA_RESOURCE": None}, "RDMA_RESOURCE"),
        ({}, {"NARWHAL_KUBERNETES_RDMA_RESOURCE": "nvidia.com/gpu"}, "two resources"),
        ({}, {"NARWHAL_KUBERNETES_SERVICE_ACCOUNT": "Bad_Name"}, "SERVICE_ACCOUNT"),
        ({}, {"NARWHAL_KUBERNETES_RUNTIME_CLASS": "Bad_Name"}, "RUNTIME_CLASS"),
        ({}, {"NARWHAL_ENGINE_API_KEY": "key"}, "NARWHAL_ENGINE_API_KEY"),
        ({}, {"NARWHAL_KUBERNETES_API_KEY_SECRET": "secret"}, "API_KEY_SECRET"),
        ({}, {"NARWHAL_KUBERNETES_SIDECAR_USER": "10001"}, "SIDECAR_USER"),
        ({}, {"NARWHAL_KUBERNETES_SIDECAR_USER": "0"}, "SIDECAR_USER"),
        ({}, {"NARWHAL_KUBERNETES_RUN_AS_GROUP": "x"}, "RUN_AS_GROUP"),
        ({}, {"NARWHAL_KUBERNETES_SIDECAR_IMAGE": "narwhal:1"}, "SIDECAR_IMAGE"),
        ({}, {"NARWHAL_KUBERNETES_MODEL_VOLUME": "{"}, "MODEL_VOLUME"),
        ({}, {"NARWHAL_KUBERNETES_MODEL_VOLUME": '{"emptyDir": {}}'}, "MODEL_VOLUME"),
        (
            {},
            {"NARWHAL_NODE_1_ATTESTATION_URL": "http://engine-1.engines.serving.svc:8010/"},
            "NARWHAL_NODE_1_ATTESTATION_URL",
        ),
        (
            {"gpu_visibility_env": "ROCR_VISIBLE_DEVICES"},
            {},
            "ROCm",
        ),
        ({}, {"NARWHAL_KUBERNETES_GPU_RESOURCE": "amd.com/gpu"}, "AMD GPU"),
    ],
    ids=[
        "image-id",
        "shared-device",
        "net-devices",
        "reserved-domain",
        "no-rdma-resource",
        "same-resources",
        "service-account",
        "runtime-class",
        "key-in-inputs",
        "secret-reference",
        "sidecar-runs-as-controller",
        "sidecar-root",
        "run-as-group",
        "sidecar-image",
        "volume-json",
        "volume-source",
        "attestation-path",
        "rocm-on-nvidia",
        "cuda-on-amd",
    ],
)
def test_prepare_refuses_invalid_kubernetes_inputs(
    prepared_kubernetes, record_settings, env_settings, cause
):
    with pytest.raises(ValueError, match=cause):
        prepared_kubernetes(record_settings=record_settings, env_settings=env_settings)


def test_prepare_refuses_custom_model_code_without_the_remote_code_flag(
    prepared_kubernetes, model_dir, kubernetes_env
):
    (model_dir / "config.json").write_text(json.dumps({"auto_map": {"AutoModel": "m.M"}}))

    with pytest.raises(ValueError, match="--trust-remote-code"):
        prepared_kubernetes(
            env_settings={"NARWHAL_MODEL_CONFIG_SHA256": digest(model_dir / "config.json")}
        )


def test_check_accepts_the_records_of_a_pod_that_ran_the_plan(
    prepared_kubernetes, pod_steps, capsys
):
    run = prepared_kubernetes()
    state = pod_steps(run)

    kubernetes.check(run, load(run), state)

    checked = json.loads((run / "checked.json").read_text())
    assert checked["plan_sha256"] == digest(run / "launch.json")
    assert (checked["backend"], checked["pod_uid"], checked["node"]) == (
        "kubernetes",
        POD_UID,
        NODE,
    )
    assert checked["planned_image"] == ENGINE_IMAGE
    assert checked["transfer_device"]["ucx_net_devices"] == f"{HCA}:1"
    assert checked["engine_version"] == "0.11.0"
    assert len(list((run / POD_RECORDS / POD_UID).iterdir())) == 2
    assert "Prefix caching is on; cache-event publication is disabled." in capsys.readouterr().out


def test_check_accepts_the_same_records_again(prepared_kubernetes, pod_steps):
    run = prepared_kubernetes()
    state = pod_steps(run)
    kubernetes.check(run, load(run), state)
    checked = (run / "checked.json").read_text()

    kubernetes.check(run, load(run), state)

    assert (run / "checked.json").read_text() == checked


def rewrite(path, **fields):
    """Update the fields of a JSON record, None removing a field."""
    record = json.loads(path.read_text())
    record.update(fields)
    record = {key: value for key, value in record.items() if value is not None}
    path.write_text(json.dumps(record))


@pytest.mark.parametrize(
    ("name", "fields", "cause"),
    [
        ("checkpoint.json", {"pod_uid": "pod"}, "names no pod UID"),
        ("checkpoint.json", {"plan_sha256": "0" * 64}, "another launch plan"),
        (
            "checkpoint.json",
            {"pod_uid": "0f0f0f0f-1111-2222-3333-555555555555"},
            "more than one pod",
        ),
        ("checkpoint.json", {"files": {}}, "delivered files"),
        ("checkpoint.json", {"error": "disk"}, "checkpoint: disk"),
        ("checkpoint.json", {"node": "node-b"}, "more than one node"),
        ("checkpoint.json", {"model_tree_sha256": "0" * 64}, "model files differ"),
        ("checkpoint.json", {"status_sha256": None}, "no model file status"),
        ("runtime-check.json", {"returncode": 2, "stderr": "boom\n"}, "exited 2: boom"),
        ("runtime-check.json", {"transfer_device": None}, "names no allocated HCA"),
        (
            "runtime-check.json",
            {
                "transfer_device": {
                    "verbs_device": "uverbs1",
                    "hca": "mlx5_1",
                    "port": 1,
                    "ucx_net_devices": "mlx5_1:1",
                }
            },
            "HCA mlx5_1:1 differs",
        ),
        ("runtime-check.json", {"verdict": {"evidence": {}, "notes": []}}, "verdict differs"),
        ("runtime-check.json", {"stdout": "NARWHAL_TOKENIZER_READY=1"}, "runtime version record"),
    ],
    ids=[
        "uid",
        "plan",
        "two-pods",
        "files",
        "error",
        "node",
        "tree",
        "status",
        "exit",
        "no-hca",
        "other-hca",
        "verdict",
        "probe-output",
    ],
)
def test_check_refuses_pod_records_that_differ_from_the_plan(
    prepared_kubernetes, pod_steps, name, fields, cause
):
    run = prepared_kubernetes()
    state = pod_steps(run)
    rewrite(state / name, **fields)

    with pytest.raises(ValueError, match=cause):
        kubernetes.check(run, load(run), state)

    assert not (run / "checked.json").exists()


def test_check_refuses_a_record_that_is_no_object(prepared_kubernetes, pod_steps):
    run = prepared_kubernetes()
    state = pod_steps(run)
    (state / "checkpoint.json").write_text("[]")

    with pytest.raises(ValueError, match="expected a JSON object"):
        kubernetes.check(run, load(run), state)


def test_check_compares_a_ucx_tcp_pod_with_its_planned_interface(
    prepared_kubernetes, pod_steps, record
):
    run = prepared_kubernetes(base=record)
    state = pod_steps(run)
    kubernetes.check(run, load(run), state)
    rewrite(state / "runtime-check.json", transfer_device={"ucx_net_devices": "eth1"})

    with pytest.raises(ValueError, match="eth0"):
        kubernetes.check(run, load(run), state)


def test_the_runtime_check_of_a_ucx_tcp_pod_uses_the_planned_interface(
    prepared_kubernetes, pod_steps, record
):
    run = prepared_kubernetes(base=record)

    state = pod_steps(run)

    device = json.loads((state / "runtime-check.json").read_text())["transfer_device"]
    assert device == {"verbs_device": None, "hca": None, "port": None, "ucx_net_devices": "eth0"}
