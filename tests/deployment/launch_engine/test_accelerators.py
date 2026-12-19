"""Tests for the GPU inventory, HCA counters and driver identity of an engine host."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from narwhal.deployment.kubernetes import jobs
from narwhal.deployment.launch_engine.accelerators import (
    HCA_COUNTERS_MISSING,
    driver_identity,
    gpu_inventory,
    hca_counter_errors,
)
from narwhal.deployment.provision import discovery
from narwhal.deployment.spec.topology import PROBE

pytestmark = pytest.mark.skipif(
    Path("/dev/kfd").exists() or Path("/proc/driver/nvidia").exists(),
    reason="the host has a GPU driver",
)


def commands(outputs):
    """Fake command runner that answers by the first two words of a command."""
    return lambda argv: outputs[" ".join(argv[:2])]


@pytest.mark.parametrize(
    ("rows", "cause"),
    [
        ("0, Test GPU, GPU-0\n", "without its PCI bus ID"),
        ("0, Test GPU, GPU-0, 00000000:01:00.0\n", "device minor is unknown"),
        ("", "empty allocation"),
    ],
    ids=["no-bus", "no-driver-file", "no-gpu"],
)
def test_gpu_inventory_refuses_gpus_it_cannot_map_to_device_nodes(rows, cause):
    run = commands(
        {"nvidia-smi --query-gpu=index,name,uuid,pci.bus_id": rows, "nvidia-smi topo": ""}
    )

    with pytest.raises(RuntimeError, match=cause):
        gpu_inventory(run)


def defined(probe):
    """Functions that a probe source defines, without the script that calls them."""
    tree = ast.parse(probe)
    tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
    namespace: dict = {}
    exec(compile(tree, "probe", "exec"), namespace)
    return namespace


# gpu_inventory reads /dev/kfd and /proc/driver/nvidia, so this test needs the module's skip.
@pytest.mark.parametrize(
    "probe", [PROBE, discovery.PROBE, jobs.POD_PROBE], ids=["topology", "discovery", "pod"]
)
@pytest.mark.parametrize(
    ("rows", "cause"),
    [("0, Test GPU, GPU-0\n", "without its PCI bus ID"), ("", "empty allocation")],
    ids=["no-bus", "no-gpu"],
)
def test_each_probe_defines_the_parsers_its_gpu_inventory_calls(probe, rows, cause):
    run = commands(
        {"nvidia-smi --query-gpu=index,name,uuid,pci.bus_id": rows, "nvidia-smi topo": ""}
    )

    with pytest.raises(RuntimeError, match=cause):
        defined(probe)["gpu_inventory"](run)


@pytest.fixture
def infiniband(tmp_path):
    """Sysfs tree of one HCA whose port 1 has a transmit counter and whose port 2 has none."""
    root = tmp_path / "infiniband"
    counters = root / "mlx5_0/ports/1/counters"
    counters.mkdir(parents=True)
    (counters / "port_xmit_data").write_text("1234\n")
    (root / "mlx5_0/ports/2").mkdir()
    (root / "mlx5_0/fw_ver").write_text("28.39.1002\n")
    return root


def test_hca_counter_errors_report_each_port_counter(infiniband):
    found = hca_counter_errors(["mlx5_0:1", "mlx5_0:2", "mlx5_9"], str(infiniband))

    assert found["mlx5_0:1"] is None
    assert found["mlx5_0:2"] == HCA_COUNTERS_MISSING
    assert "port_xmit_data" in found["mlx5_9"]


def test_hca_counter_errors_report_a_counter_that_is_no_number(infiniband):
    (infiniband / "mlx5_0/ports/1/counters/port_xmit_data").write_text("n/a\n")

    assert "invalid literal" in hca_counter_errors(["mlx5_0:1"], str(infiniband))["mlx5_0:1"]


def test_driver_identity_reports_the_gpu_compute_and_hca_firmware_versions(infiniband):
    run = commands(
        {
            "nvidia-smi --query-gpu=driver_version": "550.54\n550.54\n",
            "nvidia-smi": "| Driver Version: 550.54   CUDA Version: 12.4 |",
        }
    )

    assert driver_identity(run, str(infiniband)) == {
        "gpu_driver": "550.54",
        "compute_driver": "cuda 12.4",
        "hca_firmware": {"mlx5_0": "28.39.1002"},
    }


def test_driver_identity_reports_empty_versions_the_host_does_not_report(tmp_path):
    run = commands({"nvidia-smi --query-gpu=driver_version": "", "nvidia-smi": ""})

    assert driver_identity(run, str(tmp_path / "none")) == {
        "gpu_driver": "",
        "compute_driver": "",
        "hca_firmware": {},
    }
