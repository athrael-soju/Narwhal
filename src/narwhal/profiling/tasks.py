"""Cancellation of asyncio tasks."""

from __future__ import annotations

import asyncio
from typing import Any


async def cancel_tasks(tasks: list[asyncio.Task[Any]]) -> None:
    """Cancel the tasks and wait until each one has ended."""
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
