"""Tests for the order of the steps of the router-start stage of a router pair."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from narwhal.deployment.pipeline.commands import RemoteError
from narwhal.deployment.pipeline.run_record import PASSED
from narwhal.deployment.pipeline.supervision import SupervisionError
from narwhal.deployment.spec.hosts import Host
from narwhal.deployment.ssh.target import routers as routers_module
from narwhal.deployment.ssh.target.routers import Routers
from narwhal.deployment.ssh.target.supervised import Supervised
from narwhal.runtime.lease import DEFAULT_SAFETY_MARGIN_S
from narwhal.runtime.standby import MAX_HANDOFF_AGE_S

PRIMARY = Host("host-a", "SSH_A", None, ("router", "engine-1"))
STANDBY = Host("host-b", "SSH_B", None, ("standby-router", "engine-2"))
HOSTS = {host.id: host for host in (PRIMARY, STANDBY)}
CONTAINER = "b" * 64
LEASE = ["--lease-url", "http://witness:8400"]
OUTDATED = {"fleet_sha256": "earlier", "settings": {"lease": LEASE}}
OTHER_LEASE = {"fleet_sha256": "earlier", "settings": {"lease": ["--lease-url", "http://w0:8400"]}}


class Started:
    """Identity of a started router container."""

    def record(self) -> dict[str, str]:
        """Recorded identity."""
        return {"container_id": "c" * 64}


class Units:
    """Fake supervisor of the router container on one host."""

    def __init__(self, host: str, supervisor: Supervisor) -> None:
        self.host = host
        self.routers = supervisor.routers
        self.events = supervisor.events
        self.refused = supervisor.refused

    def running(self, name: str) -> bool:
        """Whether the host's router is running; raises RemoteError when SSH is refused."""
        if f"ssh {self.host}" in self.refused:
            raise RemoteError(self.host, "router-start", "inspect the router", Path("ssh.log"))
        return self.routers.get(self.host) == "running"

    def halt(self, name: str) -> str | None:
        """Stop the running router and keep its container."""
        self.events.append(f"halt router on {self.host}")
        if self.routers.get(self.host) != "running":
            return None
        self.routers[self.host] = f"halted {CONTAINER}"
        return CONTAINER

    def discard(self, name: str) -> bool:
        """Stop and remove the router."""
        self.events.append(f"discard router on {self.host}")
        return self.routers.pop(self.host, None) is not None

    def resume(self, name: str, container_id: str) -> bool:
        """Restart the stopped router, unless another container has replaced it."""
        self.events.append(f"resume router on {self.host}")
        if "replaced" in self.refused:
            self.routers[self.host] = "running another"
        if self.routers.get(self.host) != f"halted {container_id}":
            return False
        self.routers[self.host] = "running"
        return True

    def remove(self, name: str, container_id: str) -> bool:
        """Remove the stopped router; raises SupervisionError when removal is refused."""
        self.events.append(f"remove router on {self.host}")
        if "remove" in self.refused:
            raise SupervisionError(f"could not remove {container_id}: refused")
        return self.routers.pop(self.host, None) == f"halted {container_id}"


class Supervisor:
    """Fake supervision of the run's containers that records each step."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.argv: list[str] = []
        self.routers = {PRIMARY.id: "running", STANDBY.id: "running"}
        self.failure: str | None = None
        self.refused: set[str] = set()

    def supervisor(self, ssh: Any, host: Host, *args: Any) -> Units:
        """Container supervisor of a host."""
        return Units(host.id, self)

    def stop_former_routers(self, context: Any, ssh: Any) -> None:
        """Record the stop of the routers the fleet no longer runs."""
        self.events.append("stop former routers")

    holds = staticmethod(Supervised.holds)

    def stop_earlier(self, context: Any, units: Any, name: str) -> bool:
        """Record the stop of the earlier attempt's router, which held no lease."""
        self.events.append("stop earlier router")
        return False

    def supervise(self, context: Any, host: Host, name: str, argv: list[str], *rest: Any) -> Any:
        """Record the start of the router, which replaces the host's router or fails."""
        self.events.append(f"start {name} on {host.id}")
        self.argv = list(argv)
        if self.failure == "stuck":
            raise SupervisionError(f"could not stop narwhal-run-{name}")
        if self.failure == "ssh":
            raise RemoteError(host.id, "router-start", f"start {name}", Path("ssh.log"))
        self.routers.pop(host.id, None)
        if self.failure == "start":
            raise SupervisionError(f"narwhal-run-{name} did not keep running after its start")
        self.routers[host.id] = "running"
        return Started()


class Deployment:
    """Fake SSH deployment of a router pair."""

    def __init__(self, events: list[str]) -> None:
        self.env: dict[str, str] = {}
        self.events = events
        self.supervised = Supervisor(events)
        self.measurement = SimpleNamespace(limits_path=lambda context: "limits/fleet.json")
        self.paused: list[float] = []
        self.messages: list[str] = []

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
        """Record a progress message."""
        self.messages.append(message)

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
        standby: dict[str, Any] | None = None,
        previous: dict[str, Any] | None = None,
        kept: object = None,
        failure: str | None = None,
        refused: tuple[str, ...] = (),
    ) -> tuple[list[str], Deployment, Any]:
        events: list[str] = []
        deployment = Deployment(events)
        deployment.supervised.failure = failure
        deployment.supervised.refused.update(refused)
        found = iter(leases)

        def lease_state(self, context, ssh, host, remote_dir, routers):
            events.append("read lease")
            return next(found)

        def readmit(self, context, host, units, previous, state, url, peer):
            events.append("readmit")
            if failure == "readmit":
                raise SupervisionError("could not read narwhal-run-router")
            return kept

        monkeypatch.setattr(Routers, "_lease_state", lease_state)
        monkeypatch.setattr(
            Routers,
            "_standby_router_record",
            lambda self, context: None if standby is None else ({}, standby),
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
        try:
            outcome = Routers(deployment).router_start(context)  # type: ignore[arg-type]
        except (SupervisionError, RemoteError) as error:
            if failure is None:
                raise
            return events, deployment, error
        return events, deployment, outcome

    return run


def free(now: float = 100.0) -> dict[str, Any]:
    """Lease state with no holder."""
    return {"holder": None, "now": now, "expires_at": 0.0, "live": False}


def test_the_primary_stops_the_outdated_standby_and_waits_out_its_handoff(start):
    expired = {"holder": "host-b:1", "now": 100.0, "expires_at": 95.0, "live": False}

    events, deployment, _ = start(PRIMARY, leases=[expired, free()], standby=OUTDATED)

    assert events == [
        "stop former routers",
        "halt router on host-b",
        "read lease",
        "wait",
        "read lease",
        "start router on host-a",
        "remove router on host-b",
        "measure",
    ]
    assert deployment.paused == [pytest.approx(MAX_HANDOFF_AGE_S + DEFAULT_SAFETY_MARGIN_S - 5)]
    assert "--first-start-primary" in deployment.supervised.argv
    assert deployment.supervised.routers == {PRIMARY.id: "running"}


def test_the_primary_starts_without_waiting_when_a_running_router_holds_the_lease(start):
    live = {"holder": "host-b:1", "now": 100.0, "expires_at": 105.0, "live": True}

    events, _, _ = start(PRIMARY, leases=[live])

    assert "wait" not in events
    assert events[-2:] == ["start router on host-a", "measure"]


def test_the_standby_stops_no_router_and_starts_without_the_primary_flag(start):
    events, deployment, _ = start(STANDBY, leases=[free()], standby=OUTDATED)

    assert events == ["read lease", "start router on host-b", "measure"]
    assert "--first-start-primary" not in deployment.supervised.argv
    standby_of = deployment.supervised.argv.index("--standby-of")
    assert deployment.supervised.argv[standby_of + 1] == "http://host-a:8000"


def test_a_router_kept_by_readmission_is_measured_and_not_started_again(start):
    kept = object()

    events, _, outcome = start(PRIMARY, leases=[], previous={"status": PASSED}, kept=kept)

    assert outcome is kept
    assert events == ["stop former routers", "readmit", "measure"]


def test_a_primary_that_fails_to_start_after_the_standby_stops_leaves_the_standby_serving(start):
    events, deployment, error = start(PRIMARY, leases=[free()], standby=OUTDATED, failure="start")

    assert isinstance(error, SupervisionError)
    assert events[-2:] == ["start router on host-a", "resume router on host-b"]
    assert deployment.supervised.routers == {STANDBY.id: "running"}
    assert deployment.messages[-1].endswith(
        "restarted the stopped standby router on host-b, which serves after it acquires the "
        "lease and its takeover checks pass"
    )


def test_the_standby_stays_halted_while_the_primary_host_still_runs_a_router(start):
    events, deployment, error = start(PRIMARY, leases=[free()], standby=OUTDATED, failure="stuck")

    assert isinstance(error, SupervisionError)
    assert "resume router on host-b" not in events
    assert deployment.supervised.routers == {
        PRIMARY.id: "running",
        STANDBY.id: f"halted {CONTAINER}",
    }
    assert error.__notes__ == [
        "a router is still running on host-a, so the standby router on host-b stays stopped; "
        f"start it there with `docker start {CONTAINER[:12]}`"
    ]


REPLACED = (
    f"did not restart the stopped standby router {CONTAINER[:12]}: it was removed, replaced or "
    "is already running; check `docker ps -a` on host-b"
)


def test_a_standby_that_was_replaced_is_named_for_the_operator_to_check(start):
    events, deployment, error = start(
        PRIMARY, leases=[free()], standby=OUTDATED, failure="start", refused=("replaced",)
    )

    assert isinstance(error, SupervisionError)
    assert events[-1] == "resume router on host-b"
    assert error.__notes__ == [REPLACED]
    assert not any("restarted the stopped" in message for message in deployment.messages)


def test_a_standby_on_other_lease_options_is_removed_and_not_resumed(start):
    events, deployment, error = start(
        PRIMARY, leases=[free()], standby=OTHER_LEASE, failure="start"
    )

    assert isinstance(error, SupervisionError)
    assert events[:2] == ["stop former routers", "discard router on host-b"]
    assert "halt router on host-b" not in events
    assert "resume router on host-b" not in events
    assert deployment.supervised.routers == {}


def test_a_failed_readmission_leaves_no_standby_halted(start):
    events, deployment, error = start(
        PRIMARY, leases=[], standby=OUTDATED, previous={"status": PASSED}, failure="readmit"
    )

    assert isinstance(error, SupervisionError)
    assert events == ["stop former routers", "readmit"]
    assert deployment.supervised.routers == {PRIMARY.id: "running", STANDBY.id: "running"}


def test_a_standby_resumes_when_the_primary_host_cannot_be_checked(start):
    events, deployment, error = start(
        PRIMARY, leases=[free()], standby=OUTDATED, failure="ssh", refused=("ssh host-a",)
    )

    assert isinstance(error, RemoteError)
    assert events[-2:] == ["start router on host-a", "resume router on host-b"]
    assert deployment.supervised.routers[STANDBY.id] == "running"
    assert any("could not check whether a router is running" in n for n in error.__notes__)


def test_a_replaced_standby_keeps_the_note_that_the_primary_host_was_not_checked(start):
    _, _, error = start(
        PRIMARY,
        leases=[free()],
        standby=OUTDATED,
        failure="ssh",
        refused=("ssh host-a", "replaced"),
    )

    unchecked, replaced = error.__notes__
    assert unchecked.startswith("could not check whether a router is running on host-a (")
    assert "restarted" not in unchecked
    assert replaced == REPLACED


def test_a_standby_that_cannot_be_removed_leaves_the_started_primary_recorded(start, tmp_path):
    events, deployment, outcome = start(
        PRIMARY, leases=[free()], standby=OUTDATED, refused=("remove",)
    )

    assert outcome.products["router_identity"]["host"] == PRIMARY.id
    assert (tmp_path / "router.json").is_file()
    assert events[-2:] == ["remove router on host-b", "measure"]
    assert "could not remove the stopped router container" in deployment.messages[-1]
