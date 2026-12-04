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

ROUTER_ENV = ". ./runs/deployment/.env.router"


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
    """Stage context whose fleet-limits output holds the fleet file."""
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
        self.discarded: list[str] = []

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


@pytest.mark.parametrize(
    "before",
    [
        {"fleet_sha256": "old", "engines": {"n1": "a"}},
        {"fleet_sha256": "new", "engines": {"n1": "replaced"}},
        {"fleet_sha256": "new"},
        {},
    ],
    ids=["another-fleet-file", "no-engine-in-common", "no-engines-recorded", "no-record-file"],
)
def test_the_primary_stops_a_standby_router_that_serves_an_earlier_fleet(tmp_path, before):
    deployment = PairDeployment(tmp_path)
    state = {"fleet_sha256": "new", "engines": {"n1": "a"}}

    stopped = Routers(deployment)._stop_outdated_standby(  # type: ignore[arg-type]
        standby_context(tmp_path, before),  # type: ignore[arg-type]
        Shell(),  # type: ignore[arg-type]
        state,
    )

    assert stopped is not None
    assert stopped.id == "host-b"
    assert deployment.units.discarded == ["router"]


@pytest.mark.parametrize(
    "engines", [{"n1": "a", "n2": "b"}, {"n1": "a", "n2": "restarted"}], ids=["same", "one-kept"]
)
def test_the_primary_keeps_a_standby_router_that_serves_engines_of_the_run(tmp_path, engines):
    deployment = PairDeployment(tmp_path)
    state = {"fleet_sha256": "new", "engines": {"n1": "a", "n2": "b"}}

    stopped = Routers(deployment)._stop_outdated_standby(  # type: ignore[arg-type]
        standby_context(tmp_path, {"fleet_sha256": "new", "engines": engines}),  # type: ignore[arg-type]
        Shell(),  # type: ignore[arg-type]
        state,
    )

    assert stopped is None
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
