"""Tests for the supervised containers of an SSH deployment and the credentials they receive."""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from narwhal.deployment import credential_files
from narwhal.deployment.pipeline import supervision
from narwhal.deployment.remote import Container
from narwhal.deployment.spec.hosts import Host
from narwhal.deployment.ssh.target import supervised

from .conftest import ENGINE_KEY, ROUTER_TOKEN, RUN_ID

IMAGE = "sha256:" + "c" * 64
HOST = Host("router-a", "NARWHAL_HOST_1", None, ("router",))
ROLE_ENV = {
    "NARWHAL_ROUTER_TOKEN": ROUTER_TOKEN,
    "NARWHAL_ENGINE_KEY": ENGINE_KEY,
    "NARWHAL_FLEET": "runs/deployment/fleet.json",
}


class Docker:
    """Fake host that records each command and its input and runs containers that stay up."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, argv, *, input=None):
        """Respond to a command of the supervisor."""
        argv = list(argv)
        self.calls.append((argv, input))
        if argv[:2] == ["docker", "inspect"]:
            fields = ["d" * 64, "sha256:image", "running", "true", "false", "t0", "0", RUN_ID]
            return subprocess.CompletedProcess(argv, 0, "\n".join(fields) + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "d" * 64 + "\n" if argv[0] == "/bin/sh" else "")


class Deployment:
    """Fake SSH deployment whose fleet specifies NARWHAL_ENGINE_KEY as the engine key variable."""

    def __init__(self, fleet: Path) -> None:
        self.fleet = fleet

    def package_of(self, context):
        """Stage environment, remote directory and role files."""
        return {"NARWHAL_FLEET": str(self.fleet)}, "Narwhal-deploy/run", Path("roles")

    def ssh(self, context, env):
        """SSH client that reports the home directory."""
        return SimpleNamespace(run=lambda host, stage, operation, command: "/home/u")

    def remote(self, context):
        """Attempt directory of the stage on the host."""
        return "runs/deploy/run/stages/router-start/attempt-1"

    def container_of(self, context, host):
        """Host image container of the stage."""
        return Container(IMAGE, "Narwhal-deploy/run")

    def image_ssh(self, context, env):
        """Shell in the host image."""
        return None


@pytest.fixture
def start(tmp_path, monkeypatch):
    """Function that starts a supervised router and returns the commands it ran on its host."""
    fleet = tmp_path / "fleet.json"
    fleet.write_text(json.dumps({"engine": {"engine_api_key_env": "NARWHAL_ENGINE_KEY"}}))
    docker = Docker()
    monkeypatch.setattr(
        supervised.Supervised,
        "supervisor",
        lambda self, ssh, host, stage, run_id: supervision.Containers(run_id, docker),
    )
    context = SimpleNamespace(stage="router-start", run_id=RUN_ID)
    units = supervised.Supervised(Deployment(fleet))  # type: ignore[arg-type]

    def run(environment):
        units.supervise(
            context, HOST, "router", ["narwhal-serve", "--port", "8000"], environment, []
        )
        return docker.calls

    return run


@pytest.fixture
def started(start):
    """Commands that a supervised router start ran on its host."""
    return start(ROLE_ENV)


def test_a_supervised_container_gets_its_credentials_as_files_and_no_value_in_its_command(started):
    root = "/home/u/Narwhal-deploy/run/runs/deployment/credentials/router"
    written = {argv[-1]: data for argv, data in started if argv[-1].startswith(root + "/")}
    [script] = [argv[2] for argv, _ in started if argv[0] == "/bin/sh"]

    assert written == {
        f"{root}/NARWHAL_ENGINE_KEY": ENGINE_KEY,
        f"{root}/NARWHAL_ROUTER_TOKEN": ROUTER_TOKEN,
    }
    run = shlex.split(script.rsplit("exec docker run ", 1)[1])
    assert f"{root}:{credential_files.MOUNT}:ro" in run
    prefix = list(credential_files.prefix(["NARWHAL_ENGINE_KEY", "NARWHAL_ROUTER_TOKEN"]))
    assert run[run.index(IMAGE) + 1 :][: len(prefix)] == prefix
    assert ROUTER_TOKEN not in script
    assert ENGINE_KEY not in script


def test_a_supervised_container_requires_only_the_credentials_that_have_a_value(start):
    [script] = [
        argv[2] for argv, _ in start({**ROLE_ENV, "NARWHAL_ENGINE_KEY": ""}) if argv[0] == "/bin/sh"
    ]

    run = shlex.split(script.rsplit("exec docker run ", 1)[1])
    prefix = list(credential_files.prefix(["NARWHAL_ROUTER_TOKEN"]))
    assert run[run.index(IMAGE) + 1 :][: len(prefix)] == prefix


def test_the_environment_file_of_a_supervised_container_holds_no_credential(started):
    [environment] = [
        data for argv, data in started if argv[-1].endswith("/router.env") and data is not None
    ]

    assert "NARWHAL_FLEET=runs/deployment/fleet.json\n" in environment
    assert ROUTER_TOKEN not in environment
    assert ENGINE_KEY not in environment


def test_a_process_moved_off_a_host_leaves_no_credential_directory_there(tmp_path, monkeypatch):
    owner = Host("router-b", "NARWHAL_HOST_2", None, ("router",))
    former = Host("router-a", "NARWHAL_HOST_1", None, ())
    monkeypatch.setattr(
        supervised.Supervised,
        "supervisor",
        lambda self, ssh, host, stage, run_id: supervision.Containers(run_id, Docker()),
    )
    deployment = Deployment(tmp_path / "fleet.json")
    deployment.hosts = lambda: [owner, former]  # type: ignore[attr-defined]
    deployment.announce = lambda message: None  # type: ignore[attr-defined]
    commands: list[tuple[str, str]] = []

    def run(host, stage, operation, command):
        commands.append((host.id, command))
        return "/home/u"

    container = f"narwhal-{RUN_ID}-router"
    identity = supervision.DockerContainer(container, "d" * 64, "sha256:image", "t0", 0)
    record = {"name": "router", "host": "router-a", **identity.record()}
    context = SimpleNamespace(stage="router-start", run_id=RUN_ID, previous={"processes": [record]})

    supervised.Supervised(deployment).stop_moved(  # type: ignore[arg-type]
        context, SimpleNamespace(run=run), owner
    )

    directory = "/home/u/Narwhal-deploy/run/runs/deployment/credentials/router"
    assert ("router-a", f"rm -rf -- {directory}") in commands
