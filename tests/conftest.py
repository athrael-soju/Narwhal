"""Timeout of slow tests and the asyncio backend shared by every test package."""

from __future__ import annotations

import pytest

SLOW_TIMEOUT_S = 30


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Give the slow timeout to each slow test that sets no timeout of its own."""
    for item in items:
        if item.get_closest_marker("slow") and not item.get_closest_marker("timeout"):
            item.add_marker(pytest.mark.timeout(SLOW_TIMEOUT_S))


@pytest.fixture
def anyio_backend() -> str:
    """Asyncio as the backend of the anyio tests."""
    return "asyncio"
