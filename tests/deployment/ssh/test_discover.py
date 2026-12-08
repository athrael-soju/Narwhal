"""Tests for the host checks and engine removal of discover, and for hosts without Docker."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from narwhal.deployment.pipeline import run_record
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
    """Function that runs discover and returns its messages and the forgotten stages."""

    def discovered(env, out, shell):
        out.mkdir()
        (out / "topology.json").write_text(json.dumps({"engines": []}))

    monkeypatch.setattr(preparation.discovery, "discover", discovered)

    def run(env):
        deployment = Deployment(tmp_path / "run", env)
        monkeypatch.setattr(deployment, "ssh", lambda context, env=None: hosts)
        monkeypatch.setattr(deployment, "live_ssh", lambda instance="": hosts)
        messages, forgotten = [], []
        deployment.announce = messages.append
        attempt = tmp_path / "attempt"
        attempt.mkdir()
        context = SimpleNamespace(
            stage="discover",
            run_id=RUN_ID,
            directory=attempt,
            forget=lambda stage, instance: forgotten.append(run_record.key(stage, instance)),
        )
        deployment.preparation.discover(context)  # type: ignore[arg-type]
        return messages, forgotten

    return run


def started(entry, hosts, number, host):
    """Record entries of an engine and its sidecar that run on a host."""
    role, sidecar = f"engine-{number}", f"narwhal-{RUN_ID}-sidecar-{number}"
    for container in (role, sidecar):
        (hosts.containers(host) / container).touch()
    engine = {"name": role, "host": host, "container_id": role, "started_at": "t"}
    return [
        entry("engine-prepare", role, scope="E", products={"launch": {"host": host}}),
        entry("engine-start", role, scope="E", processes=[engine]),
    ]


def test_discover_stops_the_engines_when_one_left_the_fleet_file(
    env, entry, write_record, hosts, discover
):
    write_record(
        *started(entry, hosts, 1, "node-1"),
        *started(entry, hosts, 2, "node-2"),
        *started(entry, hosts, 3, "node-2"),
    )

    messages, forgotten = discover(env)

    assert messages == [
        "discover: stopped sidecar-3 and engine-3 on node-2, which is not in the fleet file",
        "discover: stopped sidecar-1 and engine-1 on node-1, which this run starts again",
        "discover: stopped sidecar-2 and engine-2 on node-2, which this run starts again",
    ]
    assert forgotten == ["engine-prepare[engine-3]", "engine-start[engine-3]"]
    assert [*hosts.containers("node-1").iterdir(), *hosts.containers("node-2").iterdir()] == []


@pytest.mark.parametrize("former", [None, "node-9"], ids=["same-engines", "host-left"])
def test_discover_keeps_the_engines_when_no_host_runs_a_former_engine(
    env, entry, write_record, hosts, discover, former
):
    left = started(entry, hosts, 3, former) if former else []
    write_record(*started(entry, hosts, 1, "node-1"), *left)

    assert discover(env) == ([], [])
    assert len(list(hosts.containers("node-1").iterdir())) == 2


def test_discover_refuses_hosts_that_share_a_home_directory(env, write_record, hosts, discover):
    write_record()
    hosts.shared = True

    with pytest.raises(ValueError, match="same home directory on these hosts: node-1, node-2"):
        discover(env)


IDENTITY = {"host": "node-1", "container_id": "gone", "started_at": "t"}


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
    ],
    ids=["engine", "removal", "monitoring", "images"],
)
def test_a_probe_reports_a_docker_daemon_it_cannot_reach(env, tmp_path, hosts, monkeypatch, read):
    deployment = Deployment(tmp_path / "run", env)
    monkeypatch.setattr(deployment, "live_ssh", lambda instance="": hosts)
    host = deployment.host("node-1")

    with pytest.raises(ValueError, match="cannot reach the Docker daemon"):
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
