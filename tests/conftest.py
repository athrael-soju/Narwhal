"""Configure pytest for the whole suite."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from prometheus_client.parser import text_string_to_metric_families

SLOW_TIMEOUT_S = 30
# The type, help text and label names of the families each process exports.
SERIES = Path(__file__).parent / "data" / "metric_series.json"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Give each test marked `slow` the longer time limit."""
    for item in items:
        if item.get_closest_marker("slow") and not item.get_closest_marker("timeout"):
            item.add_marker(pytest.mark.timeout(SLOW_TIMEOUT_S))


@pytest.fixture
def anyio_backend() -> str:
    """Run `@pytest.mark.anyio` tests on asyncio."""
    return "asyncio"


def families(text: str) -> dict[str, Any]:
    """Return each family's type, help text and the label names of each of its series."""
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
    """Read a scrape's families, beside those `metric_series.json` lists for the process."""

    def read(process: str, text: str) -> tuple[dict[str, Any], dict[str, Any]]:
        return families(text), json.loads(SERIES.read_text())[process]

    return read
