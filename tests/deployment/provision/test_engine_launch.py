"""Tests for the validation and adjustment of engine launch records."""

from __future__ import annotations

import json
import re

import pytest

from narwhal.deployment.provision.engine_launch import (
    check_hardware,
    expose_colocated_gpus,
    load_launches,
    profiling_limits,
    select_intra_host_transport,
    selected_launch,
)
from tests.deployment.provision.conftest import launch_document, launch_entry

SHARED = {
    "group": "g0",
    "gpu_uuid": "GPU-1",
    "device_allowance": 1.0,
    "gpu_memory_utilization": 0.9,
}
RDMA = {"transport": "ucx_rdma", "net_devices": "mlx5_0:1", "devices": ["/dev/infiniband/uverbs0"]}


def test_selected_launch_resolves_the_fabric_interface_and_the_engine_environment():
    transfer = {"transport": "ucx_tcp", "net_devices": "${NARWHAL_FABRIC_INTERFACE}", "devices": []}
    document = launch_document(**{"engine-1": launch_entry(["0", "1"], transfer=transfer)})

    record = selected_launch(document, "engine-1", {"NARWHAL_FABRIC_INTERFACE": "eth7"})

    assert record["role"] == "engine-1"
    assert record["transfer"]["gpu_tls"] == "cuda"
    assert record["environment"] == {"CUDA_VISIBLE_DEVICES": "0,1", "UCX_NET_DEVICES": "eth7"}


def test_selected_launch_accepts_an_engine_that_shares_its_gpu_within_its_budget():
    document = launch_document(**{"engine-1": launch_entry(shared_device=SHARED)})

    assert selected_launch(document, "engine-1", {})["shared_device"] == SHARED


@pytest.mark.parametrize(
    ("changes", "match"),
    [
        pytest.param({"accelerator": "<gpu>"}, "accelerator product", id="placeholder"),
        pytest.param({"gpu_ids": ["0", "0"]}, "gpu_ids", id="repeated-gpu"),
        pytest.param({"tensor_parallel_size": 2}, "tensor_parallel_size", id="tp-above-gpus"),
        pytest.param({"gpu_visibility_env": "HIP"}, "visibility variable", id="visibility"),
        pytest.param({"transfer": {"transport": "tcp"}}, "ucx_tcp or ucx_rdma", id="transport"),
        pytest.param(
            {"transfer": {"transport": "ucx_tcp", "net_devices": "${OTHER}"}},
            "NARWHAL_FABRIC_INTERFACE",
            id="other-reference",
        ),
        pytest.param(
            {"transfer": {"transport": "ucx_tcp", "net_devices": ""}}, "supply", id="no-devices"
        ),
        pytest.param(
            {"transfer": {"transport": "ucx_tcp", "net_devices": "mlx5_0:1", "devices": []}},
            "Ethernet interface names",
            id="tcp-hca",
        ),
        pytest.param(
            {"transfer": RDMA | {"net_devices": "eth1"}}, "HCA and port", id="rdma-interface"
        ),
        pytest.param({"transfer": RDMA | {"devices": []}}, "RDMA device mappings", id="rdma-maps"),
        pytest.param({"accelerator_devices": ["/dev/../etc"]}, "under /dev", id="device-path"),
        pytest.param(
            {"gpu_visibility_env": "ROCR_VISIBLE_DEVICES", "accelerator_devices": ["/dev/dri"]},
            "/dev/kfd",
            id="rocm-devices",
        ),
        pytest.param({"network_mode": "bridge"}, "host networking", id="network"),
        pytest.param({"sources": {"allocation": "a"}}, "sources", id="sources"),
        pytest.param({"shared_device": {"group": "g0"}}, "group, GPU UUID", id="shared-fields"),
        pytest.param(
            {"shared_device": SHARED, "gpu_ids": ["0", "1"]}, "one CUDA GPU", id="shared-gpus"
        ),
        pytest.param(
            {"shared_device": SHARED | {"group": ""}}, "must be nonempty", id="shared-group"
        ),
        pytest.param(
            {"shared_device": SHARED | {"device_allowance": 1.5}},
            "shared_device.device_allowance",
            id="allowance",
        ),
        pytest.param(
            {"shared_device": SHARED | {"device_allowance": 0.5}},
            "exceeds device allowance",
            id="over-allowance",
        ),
        pytest.param(
            {"shared_device": SHARED | {"gpu_memory_utilization": 0.8}},
            "differs from shared GPU budget",
            id="memory-setting",
        ),
    ],
)
def test_selected_launch_refuses_an_invalid_allocation(changes, match):
    document = launch_document(**{"engine-1": launch_entry(**changes)})

    with pytest.raises(ValueError, match=f"engine-1: .*{match}"):
        selected_launch(document, "engine-1", {})


@pytest.mark.parametrize("runtime", [None, "sglang"], ids=["missing", "not-an-object"])
def test_selected_launch_refuses_an_entry_without_a_runtime_record(runtime):
    entry = launch_entry()
    del entry["runtime"]
    if runtime is not None:
        entry["runtime"] = runtime

    with pytest.raises(ValueError, match="engine-1: the launch config requires a runtime record"):
        selected_launch(launch_document(**{"engine-1": entry}), "engine-1", {})


@pytest.mark.parametrize(
    ("document", "match"),
    [
        (launch_document(), "allocation for engine-1"),
        (launch_document() | {"schema_version": 2}, "schema version 1"),
    ],
    ids=["no-entry", "version"],
)
def test_selected_launch_refuses_a_document_without_the_role(document, match):
    with pytest.raises(ValueError, match=match):
        selected_launch(document, "engine-1", {})


def test_load_launches_refuses_a_missing_launch_file(tmp_path):
    with pytest.raises(ValueError, match="NARWHAL_LAUNCH_CONFIG"):
        load_launches(tmp_path / "missing.json", ["engine-1"], {"engine-1": {}})


def loaded(path, runtimes):
    """Launch records of one engine for each runtime change, loaded from a launch config."""
    entries = {}
    for number, changes in enumerate(runtimes, start=1):
        entry = launch_entry([str(number)])
        entry["runtime"].update(changes)
        entries[f"engine-{number}"] = entry
    path.write_text(json.dumps(launch_document(**entries)))
    return load_launches(path, list(entries), {role: {} for role in entries})


@pytest.mark.parametrize(
    ("field", "value", "first"),
    [("kv_cache_dtype", "fp8", "auto"), ("model_dtype", "float16", "bfloat16")],
)
def test_load_launches_refuses_mixed_dtypes(tmp_path, field, value, first):
    listed = f"{first} (engine-1, engine-3), {value} (engine-2)"

    with pytest.raises(
        ValueError, match=rf"^runtime\.{field} differs between engines: {re.escape(listed)}\."
    ):
        loaded(tmp_path / "launch.json", [{}, {field: value}, {}])


def test_load_launches_refuses_mixed_backends(tmp_path):
    trtllm = {
        "backend": "trtllm",
        "connector": "ucx",
        "expected_packages": {"tensorrt_llm": "1.4.0"},
        "extra_args": [],
    }

    with pytest.raises(ValueError, match=r"^runtime\.backend differs between engines"):
        loaded(tmp_path / "launch.json", [{}, trtllm])


def test_load_launches_counts_a_missing_backend_as_vllm(tmp_path):
    launches = loaded(tmp_path / "launch.json", [{"backend": "vllm"}, {"backend": None}])

    assert list(launches) == ["engine-1", "engine-2"]


def selected(**entries):
    """Validated launch records of the given entries."""
    document = launch_document(**entries)
    return {role: selected_launch(document, role, {}) for role in entries}


def test_expose_colocated_gpus_lists_each_peers_gpus_after_the_engines_own():
    launches = selected(
        **{
            "engine-1": launch_entry(["0"]),
            "engine-2": launch_entry(["1", "2"]),
            "engine-3": launch_entry(["3"], shared_device=SHARED | {"gpu_uuid": "GPU-3"}),
        }
    )

    expose_colocated_gpus(launches, [["engine-1", "engine-2", "engine-3"]])

    visible = {role: r["environment"]["CUDA_VISIBLE_DEVICES"] for role, r in launches.items()}
    assert visible == {"engine-1": "0,1,2", "engine-2": "1,2,0", "engine-3": "3"}


def nvlinked(peers):
    """Launch records of two CUDA engines with the given NVLink peers."""
    runtime = {"backend": "sglang", "environment": {}}
    return {
        role: {
            "gpu_ids": [gpu],
            "transfer": {"gpu_tls": "cuda"},
            "nvlink_peers": peers,
            "runtime": runtime,
            "environment": {},
        }
        for role, gpu in (("engine-1", "0"), ("engine-2", "1"))
    }


@pytest.mark.parametrize(
    ("peers", "hosts", "selects"),
    [
        (["0", "1"], [["engine-1", "engine-2"]], True),
        (["0"], [["engine-1", "engine-2"]], False),
        (["0", "1"], [["engine-1"], ["engine-2"]], False),
    ],
    ids=["all-nvlinked", "peer-missing", "two-hosts"],
)
def test_select_intra_host_transport_needs_one_host_whose_engines_all_reach_each_other(
    peers, hosts, selects
):
    launches = nvlinked(peers)

    select_intra_host_transport(launches, hosts)

    assert ("MC_INTRANODE_NVLINK" in launches["engine-1"]["environment"]) is selects


def test_profiling_limits_take_each_engines_sequence_limit():
    launches = selected(**{"engine-1": launch_entry(), "engine-2": launch_entry()})
    fleet = {"engines": [{"iid": "n1"}, {"iid": "n2"}]}

    assert profiling_limits(launches, fleet)["engines"] == {"n1": 8, "n2": 8}
    with pytest.raises(ValueError, match="fleet IDs"):
        profiling_limits(launches, {"engines": [{"iid": "n1"}]})


def test_check_hardware_refuses_a_fleet_whose_hardware_differs_from_a_launch():
    launches = selected(**{"engine-1": launch_entry(["0", "1"])})
    hardware = {"accelerator": "gpu-a", "accelerators_per_engine": 2, "tensor_parallel": 2}
    check_hardware({"hardware": hardware}, launches)

    with pytest.raises(ValueError, match=r"engine-1: the fleet's hardware\.tensor_parallel"):
        check_hardware({"hardware": hardware | {"tensor_parallel": 1}}, launches)


def test_load_launches_selects_each_role_from_the_launch_file(tmp_path):
    path = tmp_path / "engine-launch.json"
    path.write_text(json.dumps(launch_document(**{"engine-1": launch_entry()})))

    assert list(load_launches(path, ["engine-1"], {"engine-1": {}})) == ["engine-1"]
