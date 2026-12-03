"""Build the fixtures for the tests of the top-level modules."""

from __future__ import annotations

import json
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest

from narwhal import command_results

DATA = Path(__file__).parents[1] / "data"
# 64 hex digits, the shortest router control token `narwhal-serve` accepts.
ROUTER_TOKEN = "0123456789abcdef" * 4

Run = Callable[..., tuple[int, dict[str, Any], str]]


@pytest.fixture
def run_json(capsys: pytest.CaptureFixture[str]) -> Run:
    """Run a command callback with `--format json` and parse its result."""

    def run(
        callback: Callable[[list[str]], int], argv: list[str] | None = None, **options: Any
    ) -> tuple[int, dict[str, Any], str]:
        arguments = ["--format", "json", *(argv or [])]
        status = command_results.invoke("narwhal-test", arguments, callback, **options)
        out, err = capsys.readouterr()
        return status, json.loads(out), err

    return run


@pytest.fixture
def fleet_file(tmp_path: Path) -> Path:
    """Write a valid six-engine fleet with a 4-connection pool."""
    document = json.loads((DATA / "fleet.json").read_text())
    document["serving"] = {"max_connections": 4}
    path = tmp_path / "fleet.json"
    path.write_text(json.dumps(document))
    return path


@pytest.fixture
def router_token(monkeypatch: pytest.MonkeyPatch) -> str:
    """Set a valid router control token."""
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", ROUTER_TOKEN)
    return ROUTER_TOKEN


@pytest.fixture
def no_distribution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide every installed distribution from the package metadata."""

    def missing(name: str) -> None:
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "version", missing)
    monkeypatch.setattr(metadata, "distribution", missing)
