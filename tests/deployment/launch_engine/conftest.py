"""Fixtures for the engine launch tests: launch records, environments and prepared runs."""

from __future__ import annotations

import copy
import itertools
import json
import os
import shutil
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from narwhal.deployment.launch_engine import pod
from narwhal.deployment.launch_engine.kubernetes import MANIFESTS
from narwhal.deployment.launch_engine.plan import prepare
from narwhal.files import digest

ENGINE_VERSION = "0.11.0"
IMAGE_ID = "sha256:" + "a" * 64
ENGINE_IMAGE = "registry.test/vllm@sha256:" + "b" * 64
SIDECAR_IMAGE = "registry.test/narwhal@sha256:" + "c" * 64
POD_UID = "0f0f0f0f-1111-2222-3333-444444444444"
NODE = "node-a"
HCA = "mlx5_0"
PROBE_OUTPUT = "\n".join(
    [
        '{"vllm": "0.11.0", "nixl": "0.6.0"}',
        "NARWHAL_TOKENIZER_READY=1",
        'NARWHAL_CACHE_SETTINGS={"prefix_caching": true, "kv_events": null}',
        "NARWHAL_IMAGE_RUNTIME="
        + json.dumps({"vllm_api_version": ENGINE_VERSION, "ucx_version": "1.19.0"}),
    ]
)

Document = dict[str, Any]


def with_settings(document: Document, settings: Mapping[str, object]) -> Document:
    """Copy of a document with dotted settings applied, None removing a key."""
    document = copy.deepcopy(document)
    for dotted, value in settings.items():
        *parents, key = dotted.split(".")
        node: Any = document
        for part in parents:
            node = node.setdefault(part, {})
        if value is None:
            node.pop(key, None)
        else:
            node[key] = value
    return document


@pytest.fixture
def model_dir(tmp_path: Path) -> Path:
    """Model directory with a configuration, a tokenizer configuration and one weights file."""
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text(
        json.dumps({"torch_dtype": "bfloat16", "max_position_embeddings": 4096})
    )
    (model / "tokenizer_config.json").write_text("{}")
    (model / "weights.safetensors").write_bytes(b"weights")
    return model


@pytest.fixture
def record() -> Document:
    """Launch record of engine-1 on one CUDA GPU with vLLM over UCX TCP."""
    return {
        "role": "engine-1",
        "accelerator": "Test GPU",
        "gpu_ids": ["0"],
        "tensor_parallel_size": 1,
        "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
        "accelerator_devices": ["/dev/nvidia0"],
        "network_mode": "host",
        "transfer": {"transport": "ucx_tcp", "net_devices": "eth0", "devices": []},
        "environment": {"CUDA_VISIBLE_DEVICES": "0", "UCX_NET_DEVICES": "eth0"},
        "runtime": {
            "backend": "vllm",
            "expected_packages": {"vllm": ENGINE_VERSION, "nixl": "0.6.0"},
            "model_dtype": "bfloat16",
            "kv_cache_dtype": "auto",
            "block_size": 16,
            "kv_events": False,
            "extra_args": ["--gpu-memory-utilization", "0.4"],
        },
    }


@pytest.fixture
def launch_env(tmp_path: Path, model_dir: Path) -> dict[str, str]:
    """Deployment environment of engine-1 with a cache capture hook."""
    hook = tmp_path / "capture_hook.py"
    hook.write_text('"""Cache capture hook."""\nCAPTURE = True\n')
    return {
        "NARWHAL_ENGINE_IMAGE": IMAGE_ID,
        "NARWHAL_ENGINE_PORT": "8000",
        "NARWHAL_KV_SIDE_CHANNEL_PORT": "5600",
        "NARWHAL_NCCL_PORT": "5700",
        "NARWHAL_ATTEST_PORT": "8010",
        "NARWHAL_NODE_1_IP": "10.0.0.11",
        "NARWHAL_NODE_1_URL": "http://10.0.0.11:8000",
        "NARWHAL_NODE_1_ATTESTATION_URL": "http://10.0.0.11:8010/v1/attestation",
        "NARWHAL_UCX_TCP_PORT_RANGE": "20000-20010",
        "NARWHAL_MODEL_DIR": str(model_dir),
        "NARWHAL_MODEL_CONFIG_SHA256": digest(model_dir / "config.json"),
        "NARWHAL_ENGINE_MODEL_NAME": "test-model",
        "NARWHAL_DEPLOYMENT_REVISION": "rev-1",
        "NARWHAL_CACHE_CAPTURE_HOOK": str(hook),
        "NARWHAL_CACHE_CAPTURE_HOOK_SHA256": digest(hook),
        "NARWHAL_MODEL_REVISION": "f" * 40,
    }


@pytest.fixture
def sglang_record(record: Document) -> Document:
    """Launch record of an SGLang engine."""
    return with_settings(
        record,
        {
            "runtime": {
                "backend": "sglang",
                "expected_packages": {"sglang": "0.5.0", "mooncake-transfer-engine": "0.3.0"},
                "model_dtype": "bfloat16",
                "kv_cache_dtype": "auto",
                "kv_events": False,
                "decode_cuda_graph_memory_gb": 2,
            }
        },
    )


@pytest.fixture
def kubernetes_record(record: Document) -> Document:
    """Launch record of an engine that transfers over RDMA through one HCA port."""
    return with_settings(
        record,
        {
            "transfer": {
                "transport": "ucx_rdma",
                "net_devices": f"{HCA}:1",
                "devices": ["/dev/infiniband/uverbs0"],
            },
        },
    )


@pytest.fixture
def kubernetes_env(launch_env: dict[str, str]) -> dict[str, str]:
    """Deployment environment of an engine pod in the serving namespace."""
    return {
        **launch_env,
        "NARWHAL_ENGINE_IMAGE": ENGINE_IMAGE,
        "NARWHAL_NODE_1_URL": "http://engine-1.engines.serving.svc:8000",
        "NARWHAL_NODE_1_ATTESTATION_URL": "http://engine-1.engines.serving.svc:8010/v1/attestation",
        "NARWHAL_KUBERNETES_GPU_RESOURCE": "nvidia.com/gpu",
        "NARWHAL_KUBERNETES_RDMA_RESOURCE": "rdma.test/hca",
        "NARWHAL_KUBERNETES_MODEL_VOLUME": json.dumps({"nfs": {"server": "nfs", "path": "/m"}}),
        "NARWHAL_KUBERNETES_SERVICE_ACCOUNT": "narwhal-attestation",
        "NARWHAL_KUBERNETES_SIDECAR_IMAGE": SIDECAR_IMAGE,
    }


@pytest.fixture
def write_record(tmp_path: Path) -> Callable[[Document], Path]:
    """Function that writes a launch record to a new file."""
    names = (f"engine-launch-{n}.json" for n in itertools.count())

    def write(document: Document) -> Path:
        path = tmp_path / next(names)
        path.write_text(json.dumps(document))
        return path

    return write


@pytest.fixture
def launch_inputs(
    record: Document, launch_env: dict[str, str], write_record: Callable[[Document], Path]
) -> Callable[..., dict[str, str]]:
    """Function that builds the prepare environment from a launch record and overrides."""

    def inputs(
        *,
        base: Document | None = None,
        env: Mapping[str, str] | None = None,
        record_settings: Mapping[str, object] | None = None,
        env_settings: Mapping[str, str | None] | None = None,
    ) -> dict[str, str]:
        document = with_settings(record if base is None else base, record_settings or {})
        environment = with_settings(dict(launch_env if env is None else env), env_settings or {})
        return {**environment, "NARWHAL_ENGINE_LAUNCH_CONFIG": str(write_record(document))}

    return inputs


@pytest.fixture
def prepared(tmp_path: Path, launch_inputs: Callable[..., dict[str, str]]) -> Callable[..., Path]:
    """Function that prepares a launch directory."""

    def prepare_run(*, backend: str = "container", name: str = "run", **inputs: Any) -> Path:
        out = tmp_path / name
        prepare(out, launch_inputs(**inputs), backend=backend)
        return out

    return prepare_run


@pytest.fixture
def prepared_kubernetes(
    prepared: Callable[..., Path], kubernetes_record: Document, kubernetes_env: dict[str, str]
) -> Callable[..., Path]:
    """Function that prepares a Kubernetes launch directory."""

    def prepare_run(**inputs: Any) -> Path:
        inputs.setdefault("base", kubernetes_record)
        inputs.setdefault("env", kubernetes_env)
        return prepared(backend="kubernetes", **inputs)

    return prepare_run


def write_checked(run: Path, **fields: object) -> dict:
    """Write checked.json for the plan of a launch directory."""
    plan = json.loads((run / "launch.json").read_text())
    identity: dict[str, object] = {"image_id": IMAGE_ID}
    if plan.get("backend") == "native":
        identity = {
            "backend": "native",
            "python_executable": plan["python_executable"],
            "expected_packages": plan["expected_packages"],
        }
    checked = {
        "plan_sha256": digest(run / "launch.json"),
        "engine_version": ENGINE_VERSION,
        "prefix_caching": True,
        "kv_events": None,
        **identity,
        **fields,
    }
    (run / "checked.json").write_text(json.dumps(checked))
    return checked


@pytest.fixture
def environ(monkeypatch: pytest.MonkeyPatch) -> Callable[[Mapping[str, str]], None]:
    """Function that sets process environment variables for the test."""

    def set_all(values: Mapping[str, str]) -> None:
        for name, value in values.items():
            monkeypatch.setenv(name, value)

    return set_all


@pytest.fixture
def pod_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[Path], Path]:
    """Function that lays out the mounts of an engine pod under the test directory."""
    root = tmp_path / "pod"
    monkeypatch.setattr(pod, "ROOT", root)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.setenv(pod.POD_UID_ENV, POD_UID)
    monkeypatch.setenv(pod.NODE_NAME_ENV, NODE)

    def lay_out(run: Path) -> Path:
        manifests = json.loads((run / MANIFESTS).read_text())
        maps = {item["metadata"]["name"]: item["data"] for item in manifests["configMaps"]}
        for volume, mount in (("narwhal-hooks", pod.HOOKS), ("narwhal-pod", pod.TOOLS)):
            [name] = [
                v["configMap"]["name"]
                for v in manifests["podSpec"]["volumes"]
                if v["name"] == volume
            ]
            directory = pod.local(mount)
            directory.mkdir(parents=True)
            for key, text in maps[name].items():
                (directory / key).write_text(text)
        plan = json.loads((run / "launch.json").read_text())
        shutil.copytree(plan["model_dir"], pod.local(pod.MODEL))
        pod.local(pod.STATE).mkdir()
        pod.local(pod.ENGINE).mkdir()
        pod.local(pod.VERBS_DEVICES).mkdir(parents=True)
        (pod.local(pod.VERBS_DEVICES) / "uverbs0").touch()
        (pod.local(pod.VERBS_CLASS) / "uverbs0").mkdir(parents=True)
        (pod.local(pod.VERBS_CLASS) / "uverbs0" / "ibdev").write_text(HCA + "\n")
        return pod.local(pod.STATE)

    return lay_out


@pytest.fixture
def passing_probe(fp: Any) -> Any:
    """Fake subprocess that answers the runtime check with passing output."""
    fp.register([sys.executable, "-c", fp.any()], stdout=PROBE_OUTPUT)
    return fp


@pytest.fixture
def own_uid() -> int:
    """User ID of the test process."""
    return os.getuid()


def container_command(run: Path, name: str) -> list[str]:
    """Command of a container in the rendered pod spec."""
    spec = json.loads((run / MANIFESTS).read_text())["podSpec"]
    [container] = [c for c in spec["initContainers"] + spec["containers"] if c["name"] == name]
    return container["command"]


@pytest.fixture
def pod_steps(pod_root: Callable[[Path], Path], fp: Any, own_uid: int) -> Callable[..., Path]:
    """Function that runs the checkpoint and runtime check steps of a pod."""

    def run_steps(run: Path, output: str = PROBE_OUTPUT) -> Path:
        fp.register([sys.executable, "-c", fp.any()], stdout=output)
        state = pod_root(run)
        assert pod.main(["checkpoint", str(own_uid)]) == 0
        runtime_check = container_command(run, "runtime-check")
        assert pod.main(runtime_check[runtime_check.index("runtime-check") :]) == 0
        return state

    return run_steps
