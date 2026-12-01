"""Read what `narwhal fleet watch` draws from the router that controls a fleet."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from types import TracebackType
from typing import Any

import httpx

from .routers import STATE_PATH, NoController, RouterClient, refusal

METRICS_PATH = "/metrics"
# Seconds one frame's reads may take, including the wait for a takeover to finish.
READ_SECONDS = 5.0


class Reader:
    """Read `/narwhal/state` and `/metrics` from the router that controls the fleet.

    Each read finds the controlling router again, so the reader follows a takeover. It sends no
    control token. `check` runs after a failed read and raises when the way to the routers is gone.
    """

    def __init__(
        self,
        client: RouterClient,
        *,
        read_s: float | None = None,
        check: Callable[[], None] | None = None,
    ) -> None:
        self.client = client
        self.read_s = READ_SECONDS if read_s is None else read_s
        self.check = check
        self._loop = asyncio.new_event_loop()

    def __enter__(self) -> Reader:
        self._loop.run_until_complete(self.client.__aenter__())
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            self._cancel_pending()
            self._loop.run_until_complete(self.client.__aexit__(kind, error, traceback))
            self._cancel_pending()
        finally:
            self._loop.close()

    def _cancel_pending(self) -> None:
        # Ctrl+C stops run_until_complete mid-read and leaves the read's task pending. Closing the
        # loop with it pending makes asyncio log an InvalidStateError traceback.
        pending = [task for task in asyncio.all_tasks(self._loop) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))

    @property
    def url(self) -> str:
        """Return the router that answered the last read."""
        return self.client.url

    def fetch(self, url: str) -> tuple[dict[str, Any], str]:
        """Return the controlling router's state and metrics. `url` is unused."""
        try:
            return self._loop.run_until_complete(self._read())
        except httpx.HTTPError:
            if self.check is not None:
                self.check()
            raise

    async def _read(self) -> tuple[dict[str, Any], str]:
        response = await self.client.read(STATE_PATH, time.monotonic() + self.read_s)
        if response.status_code == 503:
            raise NoController(f"no router controls the fleet: {refusal(response)}")
        response.raise_for_status()
        state = response.json()
        if not isinstance(state, dict):
            raise ValueError(f"router {self.url} answered {STATE_PATH} with no JSON object")
        # Each router counts only what it served, so the metrics come from the router just read.
        metrics = await self.client.get(METRICS_PATH, self.read_s)
        metrics.raise_for_status()
        return state, metrics.text
