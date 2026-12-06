"""Tests for the router checks that the router-start stage runs on SSH hosts."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from narwhal.deployment.ssh.target import frontends
from narwhal.deployment.ssh.target.routers import Routers

ROUTER_ENV = ". ./runs/deployment/env/.env.router"


class Shell:
    """Fake host shell that records each script."""

    def __init__(self) -> None:
        self.scripts: list[str] = []

    def run(self, host: Any, stage: str, operation: str, script: str) -> str:
        """Record a script and return no output."""
        self.scripts.append(script)
        return ""


class Deployment:
    """Fake SSH deployment with one router host."""

    def __init__(self) -> None:
        self.shell = Shell()

    def image_ssh(self, context: Any, env: Any = None) -> Shell:
        """Shell of the host image."""
        return self.shell

    def router_role(self, identifier: str) -> str:
        """Router role of the host."""
        return "router"

    def announce(self, message: str) -> None:
        """Drop a progress message."""


@pytest.fixture
def context(tmp_path: Path) -> SimpleNamespace:
    """Stage context whose fleet-limits output contains the fleet file."""
    (tmp_path / "fleet-limits").mkdir()
    (tmp_path / "fleet-limits" / "fleet.json").write_text(json.dumps({"model": "m"}))
    return SimpleNamespace(
        stage="router-start", directory=tmp_path, outputs=lambda name: tmp_path / name
    )


@pytest.mark.parametrize(("serving", "sourced"), [(False, True), (True, False)])
def test_router_responses_load_the_control_token_only_for_the_fleet_reads(
    context, serving, sourced
):
    deployment = Deployment()

    Routers(deployment).router_responses(  # type: ignore[arg-type]
        context, SimpleNamespace(id="host-a"), {}, "/work", "http://r:8000", False, serving=serving
    )

    [script] = deployment.shell.scripts
    assert (ROUTER_ENV in script) is sourced


def test_the_overhead_measurement_loads_the_control_token(context):
    deployment = Deployment()
    (context.directory / "overhead.json").write_text(
        json.dumps({"problem": None, "overhead_seconds": 0.001, "rounds": []})
    )

    Routers(deployment)._overhead(  # type: ignore[arg-type]
        context,
        SimpleNamespace(id="host-a"),
        {},
        "/work",
        "http://r:8000",
        SimpleNamespace(router_overhead_s=0.1),
    )

    [script] = deployment.shell.scripts
    assert ROUTER_ENV in script


class Units:
    """Fake container supervisor of the standby host."""

    def __init__(self) -> None:
        self.halted: list[str] = []
        self.discarded: list[str] = []

    def halt(self, name: str) -> str:
        """Record a halted container and return its ID."""
        self.halted.append(name)
        return "c" * 64

    def discard(self, name: str) -> bool:
        """Record a discarded container."""
        self.discarded.append(name)
        return True


class PairDeployment(Deployment):
    """Fake SSH deployment with a standby router host."""

    def __init__(self, directory: Path) -> None:
        super().__init__()
        self.directory = directory
        self.units = Units()
        self.supervised = SimpleNamespace(supervisor=lambda *_: self.units)

    def owner(self, role: str) -> SimpleNamespace:
        """Host of the standby router."""
        return SimpleNamespace(id="host-b")


def standby_context(tmp_path: Path, before: dict[str, Any]) -> SimpleNamespace:
    """Stage context whose standby router ran with the given state in an earlier run."""
    (tmp_path / "earlier").mkdir()
    (tmp_path / "earlier" / "router.json").write_text(json.dumps(before))
    record = {"directory": "earlier", "processes": []}
    return SimpleNamespace(stage="router-start", run_id="run", sibling=lambda _: record)


LEASE = ["--lease-url", "http://w:8470"]


@pytest.mark.parametrize(
    "before",
    [
        {"fleet_sha256": "old", "engines": {"n1": "a"}},
        {"fleet_sha256": "new", "engines": {"n1": "replaced"}},
        {"fleet_sha256": "new"},
    ],
    ids=["another-fleet-file", "another-engine", "no-engines-recorded"],
)
def test_the_primary_halts_a_standby_router_that_serves_an_earlier_fleet(tmp_path, before):
    deployment = PairDeployment(tmp_path)
    state = {"fleet_sha256": "new", "engines": {"n1": "a"}}

    stopped = Routers(deployment)._stop_outdated_standby(  # type: ignore[arg-type]
        standby_context(tmp_path, {**before, "settings": {"lease": LEASE}}),  # type: ignore[arg-type]
        Shell(),  # type: ignore[arg-type]
        state,
        LEASE,
    )

    assert stopped == (True, "c" * 64)
    assert deployment.units.halted == ["router"]
    assert deployment.units.discarded == []


@pytest.mark.parametrize(
    "before",
    [{"fleet_sha256": "old", "settings": {"lease": ["--lease-url", "http://w0:8470"]}}, {}],
    ids=["other-lease", "no-record-file"],
)
def test_the_primary_removes_an_outdated_standby_router_on_other_lease_options(tmp_path, before):
    deployment = PairDeployment(tmp_path)
    state = {"fleet_sha256": "new", "engines": {"n1": "a"}}

    stopped = Routers(deployment)._stop_outdated_standby(  # type: ignore[arg-type]
        standby_context(tmp_path, before),  # type: ignore[arg-type]
        Shell(),  # type: ignore[arg-type]
        state,
        LEASE,
    )

    assert stopped == (True, None)
    assert deployment.units.discarded == ["router"]
    assert deployment.units.halted == []


def test_the_primary_keeps_a_standby_router_that_serves_the_fleet_of_the_run(tmp_path):
    deployment = PairDeployment(tmp_path)
    state = {"fleet_sha256": "new", "engines": {"n1": "a", "n2": "b"}}

    stopped = Routers(deployment)._stop_outdated_standby(  # type: ignore[arg-type]
        standby_context(tmp_path, dict(state)),  # type: ignore[arg-type]
        Shell(),  # type: ignore[arg-type]
        state,
        LEASE,
    )

    assert stopped == (False, None)
    assert deployment.units.halted == []
    assert deployment.units.discarded == []


CERTIFICATE = "-----BEGIN CERTIFICATE-----\n{}\n-----END CERTIFICATE-----\n"
KEY_OPEN, KEY_CLOSE = (f"-----{edge} PRIVATE " + "KEY-----\n" for edge in ("BEGIN", "END"))
KEY = KEY_OPEN + "SECRET\n" + KEY_CLOSE


@pytest.mark.parametrize(
    ("pem", "kept"),
    [
        (CERTIFICATE.format("A"), 1),
        (CERTIFICATE.format("A") + KEY + CERTIFICATE.format("B"), 2),
        ("-----BEGIN CERTIFICATE-----\nA\n" + KEY_OPEN + "SECRET\n", 0),
    ],
    ids=["one", "key-between", "truncated"],
)
def test_the_trusted_certificates_hold_complete_certificate_blocks_only(pem, kept):
    found = subprocess.run(
        ["awk", frontends.CERTIFICATE_BLOCKS], input=pem, capture_output=True, text=True, check=True
    ).stdout

    assert found.count("-----END CERTIFICATE-----") == kept
    assert "SECRET" not in found


@pytest.mark.parametrize("mounts", [None, "sha256:earlier"], ids=["unrecorded", "earlier"])
def test_a_router_with_the_mounts_of_an_earlier_release_starts_again(tmp_path, mounts):
    state = {"fleet_sha256": "f", "engines": {}, "settings": {"url": "u"}, "mounts": "sha256:now"}
    before = {key: value for key, value in state.items() if key != "mounts"}
    if mounts is not None:
        before["mounts"] = mounts
    (tmp_path / "attempt").mkdir()
    (tmp_path / "attempt/router.json").write_text(json.dumps(before))
    messages: list[str] = []
    deployment = SimpleNamespace(directory=tmp_path, announce=messages.append)
    previous = {"directory": "attempt", "products": {"router_identity": {"host": "host-a"}}}

    kept = Routers(deployment)._readmit(  # type: ignore[arg-type]
        SimpleNamespace(), SimpleNamespace(id="host-a"), None, previous, state, "u"
    )

    assert kept is None
    assert messages == [
        "router-start: host-a's router runs with the container mounts of another Narwhal "
        "version; it starts again with the current ones"
    ]
