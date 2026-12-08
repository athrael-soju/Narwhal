"""Tests for the supervised containers of an SSH deployment and the credentials they receive."""

from __future__ import annotations

import itertools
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
from narwhal.deployment.ssh.target.engines import Engines

from .conftest import ENGINE_KEY, ROUTER_TOKEN, RUN_ID

IMAGE = "sha256:" + "c" * 64
RUN_ROOT = "/home/u/Narwhal-deploy/run"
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

    def run(environment, name="router", launch="", checks=()):
        units.supervise(context, HOST, name, ["narwhal-serve"], environment, checks, launch=launch)
        return docker.calls

    run.docker = docker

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


def test_a_router_that_fails_its_health_check_stops_and_keeps_its_logs(start, monkeypatch):
    def fail(*_args):
        raise ValueError("no answer from /health")

    monkeypatch.setattr(supervised.Supervised, "wait", staticmethod(fail))

    with pytest.raises(ValueError, match="no answer") as failure:
        start(ROLE_ENV, checks=[("http://192.0.2.10:8000/health", 1)])

    commands = [argv[:2] for argv, _ in start.docker.calls]
    assert ["docker", "stop"] in commands
    assert ["docker", "rm"] not in commands
    assert failure.value.__notes__ == [
        f"router output on router-a: docker logs narwhal-{RUN_ID}-router"
    ]


def mounts(script: str) -> dict[str, str]:
    """Source and options of each mount that a supervised start gives Docker, by container path."""
    found = {}
    head, run = script.split("exec docker run ", 1)
    for line in [*(line for line in head.splitlines() if line.startswith("set -- ")), run]:
        words = [
            word.replace("$root", RUN_ROOT).replace("$home", "/home/u")
            for word in shlex.split(line)
        ]
        for flag, value in itertools.pairwise(words):
            if flag == "-v":
                source, target, *options = value.split(":")
                found[target] = ":".join([source, *options])
            elif flag == "--tmpfs":
                target, _, options = value.partition(":")
                found[target] = f"tmpfs:{options}"
            elif flag == "--mount":
                fields = dict(field.split("=", 1) for field in value.split(","))
                assert fields["type"] == "bind"
                found[fields["dst"]] = fields["src"]
    return found


LAUNCHES = f"runs/deploy/{RUN_ID}/stages/engine-prepare"


@pytest.mark.parametrize(
    ("name", "launch"),
    [("router", ""), ("witness", ""), ("sidecar-1", f"{LAUNCHES}/engine-1/attempt-1/launch")],
    ids=["router", "witness", "sidecar"],
)
def test_each_supervised_container_mounts_its_own_credential_directory_and_no_other(
    start, name, launch
):
    [script] = [argv[2] for argv, _ in start(ROLE_ENV, name, launch) if argv[0] == "/bin/sh"]

    found = mounts(script)
    environments = f"{RUN_ROOT}/runs/deployment/env"
    credentials = f"{RUN_ROOT}/runs/deployment/credentials"
    launches = f"{RUN_ROOT}/{LAUNCHES}"
    hidden = (environments, credentials, launches)
    assert found[RUN_ROOT] == RUN_ROOT
    assert {path: found[path] for path in hidden} == dict.fromkeys(hidden, "tmpfs:ro")
    assert found[credential_files.MOUNT] == f"{credentials}/{name}:ro"
    inside = {
        target: source
        for target, source in found.items()
        if target.startswith(tuple(path + "/" for path in hidden))
        or source.startswith(tuple(path + "/" for path in hidden))
    }
    own = {f"{RUN_ROOT}/{launch}": f"{RUN_ROOT}/{launch}"} if launch else {}
    assert inside == {credential_files.MOUNT: f"{credentials}/{name}:ro", **own}


def test_a_supervised_start_creates_the_directories_it_hides(tmp_path, monkeypatch):
    commands: list[str] = []
    fleet = tmp_path / "fleet.json"
    fleet.write_text(json.dumps({"engine": {}}))
    deployment = Deployment(fleet)
    deployment.ssh = lambda context, env: SimpleNamespace(  # type: ignore[method-assign]
        run=lambda host, stage, operation, command: commands.append(command) or "/home/u"
    )
    monkeypatch.setattr(
        supervised.Supervised,
        "supervisor",
        lambda self, ssh, host, stage, run_id: supervision.Containers(run_id, Docker()),
    )
    context = SimpleNamespace(stage="router-start", run_id=RUN_ID)

    supervised.Supervised(deployment).supervise(  # type: ignore[arg-type]
        context, HOST, "router", ["narwhal-serve"], {}, []
    )

    [created] = [command for command in commands if "mkdir -p " in command]
    assert created.startswith("(umask 077 && mkdir -p ")
    assert created.endswith(")")
    assert shlex.split(created[1:-1])[5:] == [
        f"{RUN_ROOT}/runs/deploy/run/stages/router-start/attempt-1",
        f"{RUN_ROOT}/runs/deployment/env",
        f"{RUN_ROOT}/runs/deployment/credentials",
        f"{RUN_ROOT}/{LAUNCHES}",
    ]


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

    directory = f"/home/u/Narwhal-deploy/{RUN_ID}/runs/deployment/credentials/router"
    assert ("router-a", f"rm -rf -- {directory}") in commands


def test_the_sidecar_mounts_back_the_launch_directory_of_its_engine():
    launch = f"{LAUNCHES}/engine-1/attempt-1/launch"
    started = supervision.DockerContainer("narwhal-x-sidecar-1", "d" * 64, "sha256:i", "t0", 0)
    calls: list[tuple[tuple, dict]] = []
    deployment = SimpleNamespace(
        owner=lambda role: HOST,
        package_of=lambda context: ({}, "Narwhal-deploy/run", Path("roles")),
        role_env=lambda package, role: {"NARWHAL_NODE_1_ATTESTATION_URL": "http://h:8471/a"},
        launch=lambda context, role: launch,
        supervised=SimpleNamespace(
            supervise=lambda *args, **kwargs: calls.append((args, kwargs)) or started
        ),
    )

    Engines(deployment).sidecar_start(  # type: ignore[arg-type]
        SimpleNamespace(instance="engine-1")  # type: ignore[arg-type]
    )

    [(args, kwargs)] = calls
    assert args[2] == "sidecar-1"
    assert kwargs == {"launch": launch}
    assert "{root}/" + launch in args[3]
