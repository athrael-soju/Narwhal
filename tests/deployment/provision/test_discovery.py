"""Tests for the hosts, addresses, URLs and records derived by discovery."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys

import pytest

from narwhal.deployment.launch_engine.accelerators import HCA_COUNTERS_MISSING
from narwhal.deployment.launch_engine.backend import launcher
from narwhal.deployment.provision import discovery
from narwhal.deployment.provision.discovery import (
    build_records,
    check_hca_counters,
    derive_hosts,
    derive_topology,
    expected_tree,
    fabric_address,
    model_file,
    nvlink_peers,
    service_url,
    start_roles,
)
from narwhal.deployment.provision.engine_launch import selected_launch
from narwhal.deployment.spec.hosts import Host
from tests.deployment.spec.conftest import observed

IMAGE = "sha256:" + "1" * 64


def inspected(address, gpus=("0",), name="gpu-a"):
    """Observation of an engine host with one fabric address and CUDA GPUs."""
    return {
        "interfaces": [
            {
                "addr_info": [
                    {"local": address, "scope": "global"},
                    {"local": "fe80::1", "scope": "link"},
                ]
            }
        ],
        "gpus": [
            {"id": gpu, "uuid": f"GPU-{gpu}", "name": name, "device": f"/dev/nvidia{gpu}"}
            for gpu in gpus
        ],
        "runtime": "cuda",
        "common_devices": ["/dev/nvidiactl"],
        "image_id": IMAGE,
        "model_sha256": "a" * 64,
        "model_dtype": "bfloat16",
        "max_model_len": 4096,
        "image_environment": {},
        "packages": {"vllm": "0.11.0", "nixl": "0.6.0"},
    }


ENV = {
    "NARWHAL_NODE_1_SSH": "user@a",
    "NARWHAL_NODE_2_SSH": "user@b",
    "NARWHAL_ENGINE_MODEL_NAME": "test-model",
    "NARWHAL_ENGINE_PORT": "8000",
    "NARWHAL_ATTEST_PORT": "8010",
    "NARWHAL_FABRIC_INTERFACE": "eth1",
}
OBSERVED = {"engine-1": inspected("10.0.0.1"), "engine-2": inspected("10.0.0.2")}


def test_derive_hosts_puts_every_role_of_one_destination_on_one_host():
    env = ENV | {"NARWHAL_NODE_3_SSH": "user@a", "NARWHAL_NODE_3_SSH_PASSWORD": "secret"}

    hosts = derive_hosts(env | {"NARWHAL_SSH_HOST_NAMES": '{"user@b": "gpu-b"}'})

    assert hosts == [
        Host(
            "node-1",
            "NARWHAL_NODE_1_SSH",
            "NARWHAL_NODE_3_SSH_PASSWORD",
            ("engine-1", "engine-3", "router"),
        ),
        Host("gpu-b", "NARWHAL_NODE_2_SSH", None, ("engine-2",)),
    ]


def test_derive_hosts_adds_the_high_availability_roles_with_a_standby_router():
    hosts = derive_hosts(ENV | {"NARWHAL_STANDBY_ROUTER_SSH": "user@c"})

    assert [host.roles for host in hosts] == [
        ("engine-1", "router", "load-balancer", "witness"),
        ("engine-2",),
        ("standby-router",),
    ]


@pytest.mark.parametrize(
    ("env", "match"),
    [
        pytest.param({"NARWHAL_NODE_1_SSH": "-oProxy"}, "NARWHAL_NODE_1_SSH", id="option"),
        pytest.param({"NARWHAL_STANDBY_ROUTER_SSH": "user@a"}, "another host", id="standby"),
        pytest.param(
            {"NARWHAL_NODE_1_SSH": "", "NARWHAL_NODE_2_SSH": "", "X": ""},
            "NARWHAL_NODE_1",
            id="empty",
        ),
    ],
)
def test_derive_hosts_refuses_an_unusable_destination(env, match):
    with pytest.raises(ValueError, match=match):
        derive_hosts(ENV | env)


def test_derive_hosts_needs_an_engine():
    with pytest.raises(ValueError, match="NARWHAL_NODE_<n>_SSH"):
        derive_hosts({"NARWHAL_ROUTER_SSH": "user@a"})


@pytest.mark.parametrize(
    ("placement", "prefill"),
    [
        ([["n1", "n2"]], {"n1"}),
        ([["n1"], ["n2", "n3"]], {"n1"}),
        ([["n1"], ["n2", "n3"], ["n4", "n5"]], {"n2", "n4"}),
    ],
    ids=["one-node", "three-engines", "two-largest-nodes"],
)
def test_start_roles_put_a_prefill_engine_on_each_of_the_largest_nodes(placement, prefill):
    roles = start_roles(placement)

    assert {engine for engine, role in roles.items() if role == "prefill"} == prefill


@pytest.mark.parametrize(
    ("env", "expected"),
    [({}, "10.0.0.1"), ({"NARWHAL_NODE_1_IP": "10.0.0.1"}, "10.0.0.1")],
    ids=["single", "override"],
)
def test_fabric_address_selects_the_one_global_address(env, expected):
    assert fabric_address(env, 1, inspected("10.0.0.1")["interfaces"]) == expected


@pytest.mark.parametrize(
    ("env", "interfaces", "match"),
    [
        ({"NARWHAL_NODE_1_IP": "x"}, [], "must contain an IP"),
        ({"NARWHAL_NODE_1_IP": "10.0.0.9"}, inspected("10.0.0.1")["interfaces"], "must match"),
        ({}, [], "needs an explicit selection"),
    ],
    ids=["not-address", "elsewhere", "none"],
)
def test_fabric_address_refuses_an_ambiguous_selection(env, interfaces, match):
    with pytest.raises(ValueError, match=f"NARWHAL_NODE_1_IP {match}"):
        fabric_address(env, 1, interfaces)


@pytest.mark.parametrize(
    ("env", "field", "expected"),
    [
        ({"NARWHAL_NODE_1_IP": "10.0.0.1"}, "URL", "http://10.0.0.1:8000"),
        (
            {"NARWHAL_NODE_1_IP": "fd00::1"},
            "ATTESTATION_URL",
            "http://[fd00::1]:8010/v1/attestation",
        ),
        ({"NARWHAL_NODE_1_URL": "http://e1:9000"}, "URL", "http://e1:9000"),
    ],
    ids=["derived", "ipv6-attestation", "supplied"],
)
def test_service_url_builds_the_engine_urls_from_the_address_and_ports(env, field, expected):
    assert service_url(ENV | env, 1, field) == expected


@pytest.mark.parametrize(
    ("env", "match"),
    [
        ({"NARWHAL_NODE_1_URL": "https://e1:9000"}, "NARWHAL_NODE_1_URL must be an HTTP"),
        ({"NARWHAL_NODE_1_URL": "http://e1"}, "NARWHAL_NODE_1_URL must be an HTTP"),
        ({"NARWHAL_NODE_1_IP": "e1"}, "NARWHAL_NODE_1_IP"),
        (
            {"NARWHAL_NODE_1_IP": "10.0.0.1", "NARWHAL_ENGINE_PORT": "0"},
            "NARWHAL_NODE_1_ENGINE_PORT",
        ),
    ],
    ids=["https", "no-port", "no-address", "port-zero"],
)
def test_service_url_refuses_an_unusable_url(env, match):
    with pytest.raises(ValueError, match=match):
        service_url(ENV | env, 1, "URL")


def test_model_file_returns_the_model_path_within_the_model_directory():
    assert model_file({"NARWHAL_MODEL_PATH": "/models/m/q4.gguf"}, 1, "/models/m") == "q4.gguf"
    assert model_file({}, 1, "/models/m") is None
    with pytest.raises(ValueError, match="engine-1: set NARWHAL_MODEL_PATH"):
        model_file({"NARWHAL_MODEL_PATH": "/models/other.gguf"}, 1, "/models/m")


def test_expected_tree_needs_a_full_checkpoint_digest():
    assert expected_tree({"NARWHAL_MODEL_TREE_SHA256": "a" * 64}, 1) == "a" * 64
    with pytest.raises(ValueError, match="engine-2: set NARWHAL_MODEL_TREE_SHA256"):
        expected_tree({"NARWHAL_NODE_2_MODEL_TREE_SHA256": "A" * 64}, 2)


def test_nvlink_peers_lists_the_gpus_every_selected_gpu_reaches():
    gpus = [
        {"id": "0", "uuid": "GPU-0", "nvlink": ["1", "2"]},
        {"id": "1", "uuid": "GPU-1", "nvlink": ["0", "2"]},
        {"id": "2", "uuid": "GPU-2", "nvlink": ["0"]},
    ]

    assert nvlink_peers(gpus, gpus[:2]) == {"nvlink_peers": ["2", "GPU-2"]}
    assert nvlink_peers([{"id": "0"}], [{"id": "0"}]) == {}


RDMA_ENV = {
    "NARWHAL_TRANSFER_TRANSPORT": "ucx_rdma",
    "NARWHAL_NODE_1_TRANSFER_NET_DEVICES": "mlx5_0:1",
    "NARWHAL_NODE_2_TRANSFER_NET_DEVICES": "mlx5_1:1",
}
SHARED_HOST = [Host("node-1", "NARWHAL_NODE_1_SSH", None, ("engine-1", "engine-2"))]


@pytest.mark.parametrize(("error", "skipped"), [(None, 0), (HCA_COUNTERS_MISSING, 1)])
def test_check_hca_counters_skips_a_port_without_counter_files(error, skipped):
    observed = {"engine-1": {"hca_counters": {"mlx5_0:1": error}}, "engine-2": {}}

    lines = check_hca_counters(SHARED_HOST, RDMA_ENV, observed)

    assert len(lines) == skipped
    assert all(line.startswith("engine-1 on node-1") for line in lines)


def test_check_hca_counters_refuses_an_unreadable_counter_of_a_shared_host():
    observed = {"engine-1": {}, "engine-2": {"hca_counters": {"mlx5_1:1": "permission denied"}}}

    with pytest.raises(ValueError, match="engine-2: HCA mlx5_1:1 counters on node-1"):
        check_hca_counters(SHARED_HOST, RDMA_ENV, observed)


def test_build_records_writes_a_fleet_and_launch_records_for_two_hosts(tmp_path):
    hosts = derive_hosts(ENV)

    fleet, launches, sources, derived = build_records(hosts, ENV, OBSERVED, tmp_path / "discover")

    assert [(e["iid"], e["role"]) for e in fleet["engines"]] == [
        ("n1", "prefill"),
        ("n2", "decode"),
    ]
    assert fleet["hardware"] == {
        "accelerator": "gpu-a",
        "accelerators_per_engine": 1,
        "tensor_parallel": 1,
    }
    assert derived["NARWHAL_NODE_2_URL"] == "http://10.0.0.2:8000"
    assert derived["NARWHAL_NODE_1_ENGINE_IMAGE"] == IMAGE
    assert sources["engine-1"]["inspection"] == str(tmp_path / "discover" / "engine-1.json")
    for role in ("engine-1", "engine-2"):
        assert selected_launch(launches, role, {})["gpu_ids"] == ["0"]


def test_media_domains_reach_launch(tmp_path):
    env = {**ENV, "NARWHAL_MEDIA_DOMAINS": '["a.example"]'}

    _, launches, _, _ = build_records(derive_hosts(env), env, OBSERVED, tmp_path / "discover")

    for role in ("engine-1", "engine-2"):
        assert selected_launch(launches, role, {})["runtime"]["media_domains"] == ["a.example"]


def test_sglang_runtime_follows_the_gpus_allocated_to_the_engine(tmp_path):
    env = ENV | {
        "NARWHAL_ENGINE_BACKEND": "sglang",
        "NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB": "2",
        "NARWHAL_GPU_IDS": "0",
    }
    observed = {}
    for number, role in enumerate(OBSERVED, start=1):
        host = inspected(f"10.0.0.{number}", ("0", "1"), name="NVIDIA B200")
        host["gpus"][1]["name"] = "NVIDIA H100 80GB HBM3"
        host["packages"] = {"sglang": "1.0.0", "mooncake-transfer-engine": "0.3.6"}
        observed[role] = host

    _, launches, _, _ = build_records(derive_hosts(env), env, observed, tmp_path / "discover")

    for role in OBSERVED:
        runtime = selected_launch(launches, role, {})["runtime"]
        assert runtime["block_size"] == 64
        assert "trtllm_mha" in runtime["extra_args"]


def observing(role, **changes):
    """Observations of two engines with changes to one role."""
    observed = copy.deepcopy(OBSERVED)
    observed[role] |= changes
    return observed


@pytest.mark.parametrize(
    ("env", "observed", "match"),
    [
        pytest.param(
            {"NARWHAL_NODE_1_LANGUAGE_MODEL_ONLY": "true"},
            OBSERVED,
            "once for the fleet",
            id="fleet",
        ),
        pytest.param(
            {"NARWHAL_MODEL_CONFIG_SHA256": "b" * 64},
            OBSERVED,
            "engine-1: model-config hash",
            id="pin",
        ),
        pytest.param({"NARWHAL_NODE_2_GPU_IDS": "7"}, OBSERVED, "engine-2: GPU_IDS", id="gpu-ids"),
        pytest.param(
            {},
            observing("engine-2", gpus=inspected("", ("0", "1"))["gpus"]),
            "matching GPU",
            id="shapes",
        ),
        pytest.param(
            {"NARWHAL_ENGINE_MODEL_NAME": ""}, OBSERVED, "spec.engines.model.name", id="model-name"
        ),
        pytest.param(
            {"NARWHAL_TRANSFER_TRANSPORT": "ucx_rdma"},
            OBSERVED,
            "engine-1: set NARWHAL_TRANSFER_DEVICES",
            id="rdma",
        ),
    ],
)
def test_build_records_refuses_inputs_that_contradict_the_inspection(
    tmp_path, env, observed, match
):
    with pytest.raises(ValueError, match=match):
        build_records(derive_hosts(ENV), ENV | env, observed, tmp_path)


@pytest.mark.parametrize("backend", ["vllm", "sglang", "trtllm"])
def test_build_records_refuses_per_engine_kv_cache_dtype(tmp_path, backend):
    env = ENV | {"NARWHAL_ENGINE_BACKEND": backend, "NARWHAL_NODE_2_KV_CACHE_DTYPE": "fp8"}

    with pytest.raises(ValueError, match="set NARWHAL_KV_CACHE_DTYPE once for the fleet"):
        build_records(derive_hosts(ENV), env, OBSERVED, tmp_path)


def test_build_records_needs_gpu_ids_for_engines_that_share_a_host(tmp_path):
    env = ENV | {"NARWHAL_NODE_2_SSH": "user@a"}
    observed = {role: inspected("10.0.0.1", ("0", "1")) for role in OBSERVED}

    with pytest.raises(ValueError, match="NARWHAL_NODE_1_GPU_IDS for colocated"):
        build_records(derive_hosts(env), env, observed, tmp_path)
    with pytest.raises(ValueError, match="engine-2: colocated GPU allocations overlap"):
        build_records(derive_hosts(env), env | {"NARWHAL_GPU_IDS": "0"}, observed, tmp_path)


class SharedGpuShell:
    """Shell whose two hosts are containers that each see both GPUs of one machine."""

    def run(self, host: Host, stage: str, operation: str, script: str, **_: object) -> str:
        """Observation of the host, with the GPUs every host reports."""
        found = observed(f"10.0.0.{host.id[-1]}", gpus=2)
        for gpu in found["gpus"]:
            gpu["uuid"] = f"GPU-{gpu['id']}"
        return json.dumps(found)


@pytest.mark.parametrize(
    ("env", "refused"),
    [
        ({}, True),
        ({"NARWHAL_NODE_1_GPU_IDS": "0", "NARWHAL_NODE_2_GPU_IDS": "1"}, False),
    ],
    ids=["same-gpus", "distinct-gpu-ids"],
)
def test_derive_topology_refuses_engines_on_hosts_that_share_a_gpu(env, refused):
    env = ENV | {"NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp"} | env
    del env["NARWHAL_FABRIC_INTERFACE"]
    hosts = derive_hosts(env)

    if refused:
        with pytest.raises(ValueError, match="node-1 and node-2 report the same GPU, GPU-0"):
            derive_topology(env, hosts, SharedGpuShell())
    else:
        found = derive_topology(env, hosts, SharedGpuShell())
        assert len(found.engines) == 2


def test_derive_topology_records_the_gpu_product_of_the_engines():
    env = ENV | {"NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp"}
    env |= {"NARWHAL_NODE_1_GPU_IDS": "0", "NARWHAL_NODE_2_GPU_IDS": "1"}
    del env["NARWHAL_FABRIC_INTERFACE"]

    found = derive_topology(env, derive_hosts(env), SharedGpuShell())

    assert found.gpu_product == "H100"


class NvlinkShell:
    """Shell whose hosts report two GPUs, joined by NVLink when asked."""

    def __init__(self, nvlink: bool) -> None:
        self.nvlink = nvlink

    def run(self, host: Host, stage: str, operation: str, script: str, **_: object) -> str:
        """Observation of the host."""
        return json.dumps(observed(f"10.0.0.{host.id[-1]}", nvlink=self.nvlink))


@pytest.mark.parametrize(
    ("node_2", "nvlink", "expected"),
    [("user@a", True, True), ("user@a", False, False), ("user@b", True, False)],
    ids=["one-nvlink-host", "one-host", "two-hosts"],
)
def test_derive_topology_records_nvlink_between_the_engines_of_one_host(node_2, nvlink, expected):
    env = ENV | {"NARWHAL_NODE_2_SSH": node_2, "NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp"}
    del env["NARWHAL_FABRIC_INTERFACE"]

    found = derive_topology(env, derive_hosts(env), NvlinkShell(nvlink))

    assert found.nvlink is expected


@pytest.mark.parametrize(("loader", "refused"), [(1, True), (0, False)], ids=["no-cat", "cat"])
def test_the_probe_refuses_an_image_without_the_shell_of_the_credential_loader(
    tmp_path, loader, refused
):
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = image ]; then echo \'[{"Id": "sha256:1", "Config": {}}]\'; exit 0; fi\n'
        f"exit {loader}\n"
    )
    docker.chmod(0o755)
    found = subprocess.run(
        [sys.executable, "-c", discovery.PROBE],
        input=json.dumps({"image": "engine"}),
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
    )

    assert found.returncode != 0
    assert ("has no /bin/sh with cat" in found.stderr) is refused


def test_check_fleet_settings_refuses_two_digit_engine_entry():
    env = {"NARWHAL_NODE_10_KV_CACHE_DTYPE": "fp8"}

    with pytest.raises(ValueError, match=r"not NARWHAL_NODE_10_KV_CACHE_DTYPE$"):
        discovery.check_fleet_settings(env, launcher("vllm"))
