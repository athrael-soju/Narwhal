"""Fixtures for the core tests: JSON command results, a fleet file and a router token."""

from __future__ import annotations

import json
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest

from narwhal import command_results

DATA = Path(__file__).parents[1] / "data"
SHORTEST_ROUTER_TOKEN = "0123456789abcdef" * 4

Run = Callable[..., tuple[int, dict[str, Any], str]]


@pytest.fixture
def run_json(capsys: pytest.CaptureFixture[str]) -> Run:
    """Run a command with `--format json` and return its status, its result and its stderr."""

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
    """Copy of the test fleet file with four connections, in the test directory."""
    document = json.loads((DATA / "fleet.json").read_text())
    document["serving"] = {"max_connections": 4}
    path = tmp_path / "fleet.json"
    path.write_text(json.dumps(document))
    return path


@pytest.fixture
def router_token(monkeypatch: pytest.MonkeyPatch) -> str:
    """Router token set in the environment."""
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", SHORTEST_ROUTER_TOKEN)
    return SHORTEST_ROUTER_TOKEN


@pytest.fixture
def no_distribution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Environment without the metadata of the Narwhal distribution."""

    def missing(name: str) -> None:
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "version", missing)
    monkeypatch.setattr(metadata, "distribution", missing)
