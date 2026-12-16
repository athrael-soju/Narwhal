"""Readiness and idle checks of engines behind a load balancer or another framework's frontend."""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime
from typing import Any

import httpx

from narwhal import backends
from narwhal.observability.metrics.families import samples

QUEUES = ("running", "waiting")
READ_S = 10.0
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
    """Model list record of a server and its condition, ready if it lists only the model."""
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
    """Engines whose models and request queues the runner checks between points."""

    def __init__(self, urls: list[str], backend: str, frontend: str | None = None):
        path, self.series = queue_series(backend)
        self.frontend = frontend
        self.urls = [] if frontend else [url.rstrip("/") for url in urls]
        self.pages = list(urls) if frontend else [url + path for url in self.urls]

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
        """Wait until every engine reports no running or waiting request, and return the record."""
        start = time.monotonic()
        result: dict[str, Any] = {"started_at": now(), "polls": 0}
        while True:
            queues: dict[str, float | None] = {}
            for index, url in enumerate(self.pages, 1):
                try:
                    # Each read waits at most until the deadline, so a hung engine can't hold the
                    # wait past it.
                    left = timeout - (time.monotonic() - start)
                    response = client.get(url, timeout=min(READ_S, max(left, 0.1)))
                    found = (
                        queued(response.text, self.series) if response.status_code == 200 else None
                    )
                except httpx.HTTPError:
                    found = None
                queues[f"e{index}"] = found
            result["polls"] += 1
            result["last"] = queues
            missing = [engine for engine, value in queues.items() if value is None]
            if not missing and not any(queues.values()):
                result["condition"] = "idle"
                break
            if time.monotonic() - start >= timeout:
                result["condition"] = "metrics_missing" if missing else "timeout"
                break
            time.sleep(poll_s)
        result["finished_at"] = now()
        result["elapsed_s"] = time.monotonic() - start
        return result
