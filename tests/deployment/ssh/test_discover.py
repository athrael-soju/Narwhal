"""Tests for the host checks of discover, engine removal and hosts without Docker."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from narwhal.deployment.pipeline import run_record
from narwhal.deployment.pipeline.supervision import DockerContainer
from narwhal.deployment.provision import images
from narwhal.deployment.ssh.commands import monitoring_tunnels
from narwhal.deployment.ssh.target import preparation
from narwhal.deployment.ssh.target.deployment import Deployment

from .conftest import RUN_ID

DOCKER = """#!/bin/sh
test -d "$CONTAINERS" || exit 1
case "$1" in
  version) ;;
  inspect)
    for name; do :; done
    test -e "$CONTAINERS/$name" || { echo "Error: No such container: $name" >&2; exit 1; }
    case "$*" in
      *Config.Labels*)
        printf '%s\\n' "$name" image running true false t 0 "$RUN" ;;
      *StartedAt*) echo "true t" ;;
      *) echo true ;;
    esac ;;
  rm) for name; do :; done; rm "$CONTAINERS/$name" ;;
  ps) ls "$CONTAINERS" ;;
esac
"""


class Hosts:
    """SSH client that runs each script in the home directory of a host, with a fake Docker."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.shared = False
        docker = directory / "bin/docker"
        docker.parent.mkdir()
        docker.write_text(DOCKER)
        docker.chmod(0o755)

    def containers(self, host: str) -> Path:
        """Directory with one file for each container of a host."""
        path = self.directory / "containers" / host
        path.mkdir(parents=True, exist_ok=True)
        return path

    def launch(self, host: str, role: str) -> Path:
        """Launch directory of an engine on a host."""
        home = self.directory / f"home-{host}"
        launches = home / images.remote_dir(RUN_ID) / images.launches(RUN_ID, role)
        path = launches / "attempt-1/launch"
        path.mkdir(parents=True)
        return path

    def run(self, host, stage, operation, script, *, payload=None):
        """Output of a script on a host."""
        home = self.directory / ("home" if self.shared else f"home-{host.id}")
        home.mkdir(exist_ok=True)
        result = subprocess.run(
            ["sh", "-c", script],
            cwd=home,
            env={
                "PATH": f"{self.directory / 'bin'}:{os.environ['PATH']}",
                "HOME": str(home),
                "CONTAINERS": str(self.directory / "containers" / host.id),
                "RUN": RUN_ID,
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            raise ValueError(result.stderr)
        return result.stdout.strip()


@pytest.fixture
def hosts(tmp_path):
    """Hosts of the test fleet."""
    return Hosts(tmp_path)


@pytest.fixture
def discover(env, tmp_path, hosts, monkeypatch):
    """Function that runs discover."""

    def discovered(env, out, shell):
        out.mkdir()
        (out / "topology.json").write_text(json.dumps({"engines": []}))

    monkeypatch.setattr(preparation.discovery, "discover", discovered)

    def run(env):
        deployment = Deployment(tmp_path / "run", env)
        monkeypatch.setattr(deployment, "ssh", lambda context, env=None: hosts)
        monkeypatch.setattr(deployment, "live_ssh", lambda instance="": hosts)
        attempt = tmp_path / "attempt"
        attempt.mkdir()
        context = SimpleNamespace(stage="discover", run_id=RUN_ID, directory=attempt)
        deployment.preparation.discover(context)  # type: ignore[arg-type]

    return run


@pytest.fixture
def inspect_engines(env, tmp_path, hosts, monkeypatch):
    """Function that inspects both engine hosts and returns its messages and forgotten stages."""

    def run():
        deployment = Deployment(tmp_path / "run", env)
        monkeypatch.setattr(deployment, "ssh", lambda context, env=None: hosts)
        monkeypatch.setattr(deployment, "remote", lambda context: "work")
        monkeypatch.setattr(deployment, "step", lambda *args, **kwargs: None)
        monkeypatch.setattr(deployment.engine_stages, "_accelerators", lambda *args: "cuda")
        monkeypatch.setattr(deployment.engine_stages, "_release_role", lambda *args: None)
        messages, forgotten = [], []
        deployment.announce = messages.append
        for role in ("engine-1", "engine-2"):
            context = SimpleNamespace(
                stage="engine-inspect",
                instance=role,
                run_id=RUN_ID,
                forget=lambda stage, instance: forgotten.append(run_record.key(stage, instance)),
            )
            deployment.engine_stages.engine_inspect(context)  # type: ignore[arg-type]
        return messages, forgotten

    return run


def started(entry, hosts, number, host):
    """Record entries of an engine and its sidecar that run on a host."""
    role, container = f"engine-{number}", f"e{number}"
    for name in (container, f"narwhal-{RUN_ID}-sidecar-{number}"):
        (hosts.containers(host) / name).touch()
    launch = hosts.launch(host, role)
    (launch / "container.id").write_text(container)
    engine = {"name": role, "host": host, "container_id": container, "started_at": "t"}
    return [
        entry("engine-prepare", role, scope="E", products={"launch": {"host": host}}),
        entry("engine-start", role, scope="E", processes=[engine]),
    ]


def test_engine_inspect_stops_the_engines_when_one_left_the_fleet_file(
    entry, write_record, hosts, inspect_engines
):
    write_record(
        *started(entry, hosts, 1, "node-1"),
        *started(entry, hosts, 2, "node-2"),
        *started(entry, hosts, 3, "node-2"),
    )

    messages, forgotten = inspect_engines()

    assert messages == [
        "engine-inspect: stopped engine-1 and sidecar-1 on node-1 before a new start",
        "engine-inspect: stopped engine-2 and sidecar-2 on node-2 before a new start",
        "engine-inspect: stopped engine-3 and sidecar-3 on node-2 "
        "because engine-3 is not in the fleet file",
    ]
    assert forgotten == ["engine-prepare[engine-3]", "engine-start[engine-3]"]
    assert [*hosts.containers("node-1").iterdir(), *hosts.containers("node-2").iterdir()] == []


@pytest.mark.parametrize("former", [None, "node-9"], ids=["same-engines", "host-left"])
def test_engine_inspect_keeps_the_engines_when_no_host_runs_a_former_engine(
    entry, write_record, hosts, inspect_engines, former
):
    left = started(entry, hosts, 3, former) if former else []
    write_record(*started(entry, hosts, 1, "node-1"), *left)

    assert inspect_engines() == ([], [])
    assert len(list(hosts.containers("node-1").iterdir())) == 2


def test_engine_inspect_forgets_a_former_engine_whose_containers_are_gone(
    entry, write_record, hosts, inspect_engines
):
    write_record(*started(entry, hosts, 1, "node-1"), *started(entry, hosts, 3, "node-2"))
    for container in hosts.containers("node-2").iterdir():
        container.unlink()

    assert inspect_engines() == ([], ["engine-prepare[engine-3]", "engine-start[engine-3]"])
    assert len(list(hosts.containers("node-1").iterdir())) == 2


def test_the_removal_of_launched_containers_requires_docker(env, tmp_path, hosts):
    deployment = Deployment(tmp_path / "run", env)
    owner = hosts.launch("node-1", "engine-1") / "docker-owner.json"
    owner.write_text(json.dumps({"label": "a" * 32}))

    with pytest.raises(ValueError, match="cannot reach the Docker daemon"):
        deployment.teardown.remove_launched(
            hosts,
            deployment.host("node-1"),
            images.remote_dir(RUN_ID),
            {"run_id": RUN_ID},
            "engine-1",
        )


def test_discover_refuses_hosts_that_share_a_home_directory(env, write_record, hosts, discover):
    write_record()
    hosts.shared = True

    with pytest.raises(ValueError, match="same home directory on these hosts: node-1, node-2"):
        discover(env)


IDENTITY = {"host": "node-1", "container_id": "gone", "started_at": "t"}
ROUTER = {
    "kind": DockerContainer.kind,
    "container": f"narwhal-{RUN_ID}-router",
    "image_id": "image",
    "restarts": 0,
}


@pytest.mark.parametrize(
    "read",
    [
        lambda found, ssh, host: found.engine_stages.container_state(ssh, host, "s", IDENTITY),
        lambda found, ssh, host: found.engine_stages.remove_container(ssh, host, "s", IDENTITY, ""),
        lambda found, ssh, host: found.frontends.monitoring_running(
            "", {"host": "node-1", "containers": {"grafana": "gone"}}
        ),
        lambda found, ssh, host: found.preparation.host_images_now(
            "node-1", {"host": "node-1", "images": {"narwhal": "gone"}}
        ),
        lambda found, ssh, host: found.routers.confirmed(
            {**IDENTITY, **ROUTER},
            "router-start",
            lambda ssh, host: None,
        ),
    ],
    ids=["engine", "removal", "monitoring", "images", "router"],
)
def test_a_probe_reports_a_docker_daemon_it_cannot_reach(
    env, tmp_path, write_record, hosts, monkeypatch, read
):
    write_record()
    deployment = Deployment(tmp_path / "run", env)
    monkeypatch.setattr(deployment, "live_ssh", lambda instance="": hosts)
    host = deployment.host("node-1")

    with pytest.raises(ValueError, match=r"cannot reach the Docker daemon|could not read narwhal-"):
        read(deployment, hosts, host)

    hosts.containers("node-1")
    assert read(deployment, hosts, host) is None


@pytest.mark.parametrize(
    ("prometheus", "grafana", "commands"),
    [
        ("", "", [" --forward 19090:9090 --forward 13000:3000  # Prometheus and Grafana"]),
        (
            "0.0.0.0:9091",
            "localhost",
            [" --forward 19090:9091 --forward 13000:3000  # Prometheus and Grafana"],
        ),
        (
            "192.0.2.5:9090",
            "[2001:db8::5]",
            [
                " --remote-address 192.0.2.5 --forward 19090:9090  # Prometheus",
                " --remote-address 2001:db8::5 --forward 13000:3000  # Grafana",
            ],
        ),
        ("metrics.example.com:9090", "", [" --forward 13000:3000  # Grafana"]),
    ],
    ids=["default", "wildcard", "addresses", "host-name"],
)
def test_the_monitoring_tunnels_follow_the_configured_listeners(prometheus, grafana, commands):
    env = {
        "NARWHAL_PROMETHEUS_LISTEN_ADDRESS": prometheus,
        "NARWHAL_GRAFANA_BIND_ADDRESS": grafana,
    }

    found = monitoring_tunnels("", env)

    assert found == ["narwhal deploy tunnel" + command for command in commands]
