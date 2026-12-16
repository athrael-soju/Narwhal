"""Tests for the engine GPU options that the monitoring stage passes to the stack command."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment.ssh.target.frontends import engine_gpu_options

GPU = "GPU-00000000-0000-0000-0000-00000000000{}"


@pytest.fixture
def discovered(tmp_path):
    """Discover output of two engines that share one host with four GPUs."""
    (tmp_path / "config").mkdir()
    (tmp_path / "discovery").mkdir()
    launches = {"engine-1": {"gpu_ids": ["0", "1"]}, "engine-2": {"gpu_ids": [GPU.format(3)]}}
    (tmp_path / "config" / "engine-launch.local.json").write_text(json.dumps({"engines": launches}))
    gpus = [{"id": str(n), "uuid": GPU.format(n)} for n in range(4)]
    for role in launches:
        (tmp_path / "discovery" / f"{role}.json").write_text(json.dumps({"gpus": gpus}))
    return tmp_path


def stage_env(discovered, port="9400", host="10.0.1.5"):
    """Stage environment with the exporter port and the URL of each engine."""
    env = {
        "NARWHAL_LAUNCH_CONFIG": str(discovered / "config" / "engine-launch.local.json"),
        "NARWHAL_NODE_1_URL": f"http://{host}:8001",
        "NARWHAL_NODE_2_URL": f"http://{host}:8002",
    }
    return env | ({"NARWHAL_GPU_EXPORTER_PORT": port} if port else {})


def test_each_engine_gpu_is_scraped_from_the_exporter_on_its_host(discovered):
    options = engine_gpu_options(discovered, stage_env(discovered), ["engine-1", "engine-2"])

    assert options == [
        "--engine-gpu",
        f"n1={GPU.format(0)}@http://10.0.1.5:9400",
        "--engine-gpu",
        f"n1={GPU.format(1)}@http://10.0.1.5:9400",
        "--engine-gpu",
        f"n2={GPU.format(3)}@http://10.0.1.5:9400",
    ]


def test_an_ipv6_engine_host_is_bracketed(discovered):
    env = stage_env(discovered, host="[fd00::5]")

    options = engine_gpu_options(discovered, env, ["engine-2"])

    assert options[1] == f"n2={GPU.format(3)}@http://[fd00::5]:9400"


def test_a_fleet_without_the_exporter_port_scrapes_no_gpu(discovered):
    assert engine_gpu_options(discovered, stage_env(discovered, port=""), ["engine-1"]) == []


def test_gpus_without_a_uuid_refuse_the_exporter_port(discovered):
    rocm = [{"id": str(n), "name": "AMD Instinct MI300X"} for n in range(4)]
    (discovered / "discovery" / "engine-1.json").write_text(json.dumps({"gpus": rocm}))

    with pytest.raises(ValueError, match="engine-1: NARWHAL_GPU_EXPORTER_PORT needs NVIDIA GPUs"):
        engine_gpu_options(discovered, stage_env(discovered), ["engine-1"])
