"""Tests for the order of the steps of the router-start stage of a router pair."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from narwhal.deployment.pipeline.run_record import PASSED
from narwhal.deployment.spec.hosts import Host
from narwhal.deployment.ssh.target import routers as routers_module
from narwhal.deployment.ssh.target.routers import Routers
from narwhal.deployment.ssh.target.supervised import Supervised
from narwhal.runtime.lease import DEFAULT_SAFETY_MARGIN_S
from narwhal.runtime.standby import MAX_HANDOFF_AGE_S

PRIMARY = Host("host-a", "SSH_A", None, ("router", "engine-1"))
STANDBY = Host("host-b", "SSH_B", None, ("standby-router", "engine-2"))
HOSTS = {host.id: host for host in (PRIMARY, STANDBY)}


class Started:
    """Identity of a started router container."""

    def record(self) -> dict[str, str]:
        """Recorded identity."""
        return {"container_id": "c" * 64}


class Supervisor:
    """Fake supervision of the run's containers that records each step."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.argv: list[str] = []

    def supervisor(self, *args: Any) -> object:
        """Container supervisor of a host."""
        return object()

    def stop_former_routers(self, context: Any, ssh: Any) -> None:
        """Record the stop of the routers the fleet no longer runs."""
        self.events.append("stop former routers")

    holds = staticmethod(Supervised.holds)

    def stop_earlier(self, context: Any, units: Any, name: str) -> bool:
        """Record the stop of the earlier attempt's router, which held no lease."""
        self.events.append("stop earlier router")
        return False

    def supervise(self, context: Any, host: Host, name: str, argv: list[str], *rest: Any) -> Any:
        """Record the start of the router."""
        self.events.append(f"start {name} on {host.id}")
        self.argv = list(argv)
        return Started()


class Deployment:
    """Fake SSH deployment of a router pair."""

    def __init__(self, events: list[str]) -> None:
        self.env: dict[str, str] = {}
        self.events = events
        self.supervised = Supervisor(events)
        self.measurement = SimpleNamespace(limits_path=lambda context: "limits/fleet.json")
        self.paused: list[float] = []

    def host(self, identifier: str) -> Host:
        """Host by ID."""
        return HOSTS[identifier]

    def router_role(self, identifier: str) -> str:
        """Router role of a host."""
        return "router" if identifier == PRIMARY.id else "standby-router"

    def router_url(self, identifier: str) -> str:
        """Router URL of a host."""
        return f"http://{identifier}:8000"

    def owner(self, role: str) -> Host:
        """Host of a role."""
        return PRIMARY if role == "router" else STANDBY

    def package_of(self, context: Any) -> tuple[dict[str, str], str, Path]:
        """Stage environment, remote directory and role files."""
        return {}, "Narwhal-deploy/run", Path("roles")

    def ssh(self, context: Any, env: Any) -> object:
        """SSH client."""
        return object()

    def engines(self) -> list[str]:
        """Engine roles."""
        return ["engine-1", "engine-2"]

    def remote(self, context: Any) -> str:
        """Attempt directory on the host."""
        return "runs/deploy/run/stages/router-start/attempt-1"

    def role_env(self, package: Path, role: str) -> dict[str, str]:
        """Role environment."""
        return {}

    def announce(self, message: str) -> None:
        """Drop a progress message."""

    def pause(self, seconds: float) -> None:
        """Record a wait."""
        self.events.append("wait")
        self.paused.append(seconds)


@pytest.fixture
def start(tmp_path, monkeypatch):
    """Function that runs router-start on a host and returns the steps and the deployment."""
    (tmp_path / "fleet-limits").mkdir()
    (tmp_path / "fleet-limits" / "fleet.json").write_text(json.dumps({"model": "m"}))
    pair = SimpleNamespace(witness_url="http://witness:8400")
    monkeypatch.setattr(routers_module, "settings", lambda env: SimpleNamespace())
    monkeypatch.setattr(routers_module, "paired", lambda env: True)
    monkeypatch.setattr(routers_module, "pair", lambda env: pair)
    monkeypatch.setattr(Routers, "_router_stop_timeout", staticmethod(lambda fleet: 30))

    def run(
        host: Host,
        *,
        leases: list[dict[str, Any]],
        outdated: Host | None = None,
        previous: dict[str, Any] | None = None,
        kept: object = None,
    ) -> tuple[list[str], Deployment, Any]:
        events: list[str] = []
        deployment = Deployment(events)
        found = iter(leases)

        def lease_state(self, context, ssh, host, remote_dir, routers):
            events.append("read lease")
            return next(found)

        def stop_outdated(self, context, ssh, state):
            events.append("stop outdated standby")
            return outdated

        def readmit(self, context, host, units, previous, state, url, peer):
            events.append("readmit")
            return kept

        monkeypatch.setattr(Routers, "_lease_state", lease_state)
        monkeypatch.setattr(Routers, "_stop_outdated_standby", stop_outdated)
        monkeypatch.setattr(
            Routers,
            "_stop_other_lease_standby",
            lambda self, context, ssh, options: events.append("stop standby on other lease"),
        )
        monkeypatch.setattr(Routers, "_readmit", readmit)
        monkeypatch.setattr(Routers, "_measure", lambda self, *args: events.append("measure"))
        context = SimpleNamespace(
            stage="router-start",
            instance=host.id,
            directory=tmp_path,
            run_id="run",
            previous=previous,
            outputs=lambda name: tmp_path / name,
            product=lambda name, role: f"{role}-identity",
        )
        outcome = Routers(deployment).router_start(context)  # type: ignore[arg-type]
        return events, deployment, outcome

    return run


def free(now: float = 100.0) -> dict[str, Any]:
    """Lease state with no holder."""
    return {"holder": None, "now": now, "expires_at": 0.0, "live": False}


def test_the_primary_stops_the_outdated_standby_and_waits_out_its_handoff(start):
    expired = {"holder": "host-b:1", "now": 100.0, "expires_at": 95.0, "live": False}

    events, deployment, _ = start(PRIMARY, leases=[expired, free()], outdated=STANDBY)

    assert events == [
        "stop former routers",
        "stop standby on other lease",
        "stop outdated standby",
        "read lease",
        "wait",
        "read lease",
        "start router on host-a",
        "measure",
    ]
    assert deployment.paused == [pytest.approx(MAX_HANDOFF_AGE_S + DEFAULT_SAFETY_MARGIN_S - 5)]
    assert "--first-start-primary" in deployment.supervised.argv


def test_the_primary_starts_without_waiting_when_a_running_router_holds_the_lease(start):
    live = {"holder": "host-b:1", "now": 100.0, "expires_at": 105.0, "live": True}

    events, _, _ = start(PRIMARY, leases=[live])

    assert "wait" not in events
    assert events[-2:] == ["start router on host-a", "measure"]


def test_the_standby_stops_no_router_and_starts_without_the_primary_flag(start):
    events, deployment, _ = start(STANDBY, leases=[free()])

    assert events == ["read lease", "start router on host-b", "measure"]
    assert "--first-start-primary" not in deployment.supervised.argv
    standby_of = deployment.supervised.argv.index("--standby-of")
    assert deployment.supervised.argv[standby_of + 1] == "http://host-a:8000"


def test_a_router_kept_by_readmission_is_measured_and_not_started_again(start):
    kept = object()

    events, _, outcome = start(PRIMARY, leases=[], previous={"status": PASSED}, kept=kept)

    assert outcome is kept
    assert events == [
        "stop former routers",
        "stop standby on other lease",
        "readmit",
        "measure",
    ]
