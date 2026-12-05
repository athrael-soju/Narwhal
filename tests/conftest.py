"""Slow test timeout, asyncio backend, metric series, handoff signatures and attestation key."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from prometheus_client.parser import text_string_to_metric_families
from pytest_subprocess.fake_process import FakeProcess
from pytest_subprocess.process_dispatcher import ProcessDispatcher

SLOW_TIMEOUT_S = 30
SERIES = Path(__file__).parent / "data" / "metric_series.json"
# 64 hex digits, the shortest hex attestation key.
ATTESTATION_KEY = "5a" * 32


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Give the slow timeout to each slow test that sets no timeout of its own."""
    for item in items:
        if item.get_closest_marker("slow") and not item.get_closest_marker("timeout"):
            item.add_marker(pytest.mark.timeout(SLOW_TIMEOUT_S))


# pytest-subprocess numbers fake pids from 1, and the code under test signals the process
# group of a command it started, so a fake pid would name a real group such as init's. No
# system gives a process an ID this high.
FAKE_PIDS = 1 << 30


@pytest.fixture
def fp(fp: FakeProcess) -> FakeProcess:
    """Fake subprocesses whose pids name no real process group."""
    ProcessDispatcher._pid = max(ProcessDispatcher._pid, FAKE_PIDS)
    return fp


@pytest.fixture
def anyio_backend() -> str:
    """Asyncio as the backend of the anyio tests."""
    return "asyncio"


def families(text: str) -> dict[str, Any]:
    """Type, help text and series label names of each family in metrics text."""
    found: dict[str, Any] = {}
    for family in text_string_to_metric_families(text):
        series: dict[str, set[str]] = {}
        for sample in family.samples:
            series.setdefault(sample.name, set()).update(sample.labels)
        found[family.name] = {
            "type": family.type,
            "help": family.documentation,
            "series": {name: sorted(labels) for name, labels in sorted(series.items())},
        }
    return found


@pytest.fixture
def metric_series() -> Callable[[str, str], tuple[dict[str, Any], dict[str, Any]]]:
    """Reader of the families in a scrape and the families recorded for a process."""

    def read(process: str, text: str) -> tuple[dict[str, Any], dict[str, Any]]:
        return families(text), json.loads(SERIES.read_text())[process]

    return read


@pytest.fixture
def attestation_key(tmp_path) -> Path:
    """File that contains the test fleet's attestation key."""
    path = tmp_path / "attestation.key"
    path.write_text(ATTESTATION_KEY + "\n")
    return path


@pytest.fixture
def earlier_signature() -> Callable[[dict[str, Any], bytes, str], str]:
    """Handoff signature as a router of the release before handoff version 3 computes it."""

    def sign(doc: dict[str, Any], body: bytes, token: str) -> str:
        head = json.dumps(["handoff", doc["epoch"], doc["holder"], doc["at"]]).encode()
        digest = hmac.new(token.encode(), head + b"\n" + body, hashlib.sha256).hexdigest()
        return f"sha256={digest}"

    return sign
