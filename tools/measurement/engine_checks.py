"""Model and queue checks of engines behind a load balancer, or of a frontend and its engines."""

from __future__ import annotations

import math
import re
import time
from datetime import UTC, datetime
from typing import Any

import httpx

from narwhal import backends
from narwhal.observability.metrics.families import samples

QUEUES = ("running", "waiting")
READ_S = 10.0
SETTLE_S = 1.0
# Shorter than the 5 s keep-alive of the engine and router servers, so the client closes an idle
# connection before the server does.
KEEPALIVE = httpx.Limits(keepalive_expiry=4.0)
SERIES = re.compile(r"\(([\w:]+)\{@sel\}\)")


def now() -> str:
    """Current UTC time as an ISO 8601 string."""
    return datetime.now(UTC).isoformat()


def queue_series(backend: str) -> tuple[str, tuple[str, ...]]:
    """Metrics path and running and waiting request gauges of a backend."""
    metrics = backends.load(backend).metrics
    names = []
    for queue in QUEUES:
        found = SERIES.search(metrics.dashboard_series.get(queue, ""))
        if found is None:
            raise ValueError(f"the {backend} backend reports no {queue} request gauge")
        names.append(found.group(1))
    return metrics.path, tuple(names)


def queued(page: str, names: tuple[str, ...]) -> float | None:
    """Sum of the named gauges' absolute values in a Prometheus page, or None if one is missing."""
    # Absolute values, so a negative gauge can't cancel a busy one. A NaN sum stays busy.
    found = [sample for sample in samples(page) if sample.name in names]
    if {sample.name for sample in found} != set(names):
        return None
    return sum(abs(sample.value) for sample in found)


def listing(client: httpx.Client, url: str, model: str) -> tuple[dict, str]:
    """Model list record of a server and its condition, ready if the server lists only the model."""
    item: dict[str, Any] = {}
    try:
        response = client.get(url + "/v1/models")
        item["status"] = response.status_code
        if response.status_code != 200:
            return item, "models_unavailable"
        item["models"] = [entry.get("id") for entry in response.json()["data"]]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as error:
        item["error"] = str(error)
        return item, "probe_error"
    return item, "ready" if item["models"] == [model] else "model_mismatch"


class Engines:
    """Engines, or a frontend and its engines, that the runner checks between points."""

    def __init__(self, urls: list[str], backend: str, frontend: str | None = None):
        path, self.series = queue_series(backend)
        self.frontend = frontend
        self.urls = [] if frontend else [url.rstrip("/") for url in urls]
        self.pages = list(urls) if frontend else [url + path for url in self.urls]
        # A request that moves from a prefill engine to a decode engine can show on neither page
        # while the runner reads them one after another.
        self.settle_s = SETTLE_S if frontend else 0.0

    def probe(self, client: httpx.Client, model: str) -> dict:
        """Readiness record of the frontend, or of each engine, required to list only the model."""
        result: dict[str, Any] = {"at": now()}
        if self.frontend:
            result["frontend"], result["condition"] = listing(client, self.frontend, model)
            return result
        result["engines"] = []
        condition = "ready"
        for index, url in enumerate(self.urls, 1):
            item, found = listing(client, url, model)
            result["engines"].append({"engine": f"e{index}", **item})
            if found != "ready":
                condition = found
        result["condition"] = condition
        return result

    def wait_idle(self, client: httpx.Client, timeout: float, poll_s: float = 0.25) -> dict:
        """Wait until every engine's queue gauges read zero, for a second behind a frontend."""
        if self.frontend:
            # The API key belongs to the frontend, so the runner reads the engines'
            # metrics pages without it.
            with httpx.Client(trust_env=False, limits=KEEPALIVE) as reader:
                return self._wait_idle(reader, timeout, poll_s)
        return self._wait_idle(client, timeout, poll_s)

    def _wait_idle(self, client: httpx.Client, timeout: float, poll_s: float) -> dict:
        start = time.monotonic()
        result: dict[str, Any] = {"started_at": now(), "polls": 0}
        idle_since = None
        while True:
            queues: dict[str, float | None] = {}
            for index, url in enumerate(self.pages, 1):
                try:
                    # Near or past the deadline, the runner gives each read a timeout of at least
                    # the settle time, and at least 0.1 s, so a slow engine still returns its
                    # gauges. After a failed read or a missing gauge in this poll, the runner drops
                    # the settle time from that minimum, so hung engines can't hold the wait long
                    # past the deadline.
                    left = timeout - (time.monotonic() - start)
                    floor = 0.1 if None in queues.values() else max(self.settle_s, 0.1)
                    response = client.get(url, timeout=min(READ_S, max(left, floor)))
                    found = (
                        queued(response.text, self.series) if response.status_code == 200 else None
                    )
                except httpx.HTTPError:
                    found = None
                queues[f"e{index}"] = found
            result["polls"] += 1
            result["last"] = {
                engine: value if value is None or math.isfinite(value) else str(value)
                for engine, value in queues.items()
            }
            missing = [engine for engine, value in queues.items() if value is None]
            if missing or any(queues.values()):
                idle_since = None
            else:
                idle_since = time.monotonic() if idle_since is None else idle_since
                if time.monotonic() - idle_since >= self.settle_s:
                    result["condition"] = "idle"
                    break
            # Engines that read zero before the deadline get the rest of their settle time.
            if time.monotonic() - start >= timeout and (
                idle_since is None or idle_since - start >= timeout
            ):
                result["condition"] = "metrics_missing" if missing else "timeout"
                break
            time.sleep(poll_s)
        result["finished_at"] = now()
        result["elapsed_s"] = time.monotonic() - start
        return result
