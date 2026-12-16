"""Tests for the engine GPU options that the monitoring stage passes to the stack command."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from narwhal.deployment.ssh.target.frontends import Frontends, engine_gpu_options

GPU = "GPU-00000000-0000-0000-0000-00000000000{}"


@pytest.fixture
def discovered(tmp_path):
    """Launch configuration and discovery output of two engines sharing one host with four GPUs."""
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


def test_each_engine_gpu_is_scraped_on_the_configured_port(discovered):
    options = engine_gpu_options(discovered, stage_env(discovered, port="9500"), ["engine-2"])

    assert options[1] == f"n2={GPU.format(3)}@http://10.0.1.5:9500"


@pytest.mark.parametrize("port", [{}, {"NARWHAL_GPU_EXPORTER_PORT": ""}], ids=["unset", "empty"])
def test_a_fleet_without_the_exporter_port_scrapes_no_gpu(discovered, port):
    env = stage_env(discovered, port="") | port

    assert engine_gpu_options(discovered, env, ["engine-1"]) == []


@pytest.mark.parametrize(
    "gpus",
    [
        [{"id": str(n), "name": "AMD Instinct MI300X"} for n in range(4)],
        [{"id": str(n), "uuid": "MIG-1"} for n in range(4)],
        [{"id": str(n), "uuid": GPU.format("A")} for n in range(4)],
        [{"id": "0", "uuid": GPU.format(0)}, {"id": "1"}],
        [],
    ],
    ids=["no-uuid", "other-uuid", "capitals", "one-uuid", "no-gpu"],
)
def test_an_engine_without_nvidia_gpus_refuses_the_exporter_port(discovered, gpus):
    (discovered / "discovery" / "engine-1.json").write_text(json.dumps({"gpus": gpus}))

    with pytest.raises(ValueError, match=r"engine-1: .* Unset spec\.ssh\.monitoring\.gpuExporter"):
        engine_gpu_options(discovered, stage_env(discovered), ["engine-1"])


class Deployment:
    """Fake SSH deployment of two engines whose monitoring step records its command."""

    def __init__(self, env: dict[str, str], stage: dict[str, str]) -> None:
        self.env = env
        self.stage = stage
        self.commands: list[str] = []

    def host(self, role: str) -> SimpleNamespace:
        """Host of a role."""
        return SimpleNamespace(id="node-1")

    def primary(self) -> str:
        """Role of the primary router."""
        return "router"

    def package_of(self, context: object) -> tuple[dict[str, str], str, Path]:
        """Stage environment, remote directory and role files."""
        return self.stage, "/srv/narwhal", Path("roles")

    def engines(self) -> list[str]:
        """Engine roles."""
        return ["engine-1", "engine-2"]

    def role_env(self, package: Path, role: str) -> dict[str, str]:
        """Role file of an engine without an attestation sidecar."""
        return {}

    def step(
        self, context: object, host: object, role: str, operation: str, command: str, **_: object
    ) -> str:
        """Record a command and return empty output."""
        self.commands.append(command)
        return ""

    def ssh(self, context: object, env: object) -> SimpleNamespace:
        """Shell whose container list is empty."""
        return SimpleNamespace(run=lambda *args: "")

    def announce(self, message: str) -> None:
        """Drop a progress message."""


def test_the_monitoring_stage_passes_each_engine_gpu(env, discovered):
    deployment = Deployment(env, stage_env(discovered))
    context = SimpleNamespace(stage="monitoring", outputs=lambda name: discovered)

    Frontends(deployment).monitoring(context)

    [command] = deployment.commands
    assert f"--engine-gpu n2={GPU.format(3)}@http://10.0.1.5:9400" in command
