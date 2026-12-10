"""Readiness and idle checks of aggregated engines that a load balancer serves without a router."""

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


class Engines:
    """Aggregated engines whose models and request queues the runner checks between points."""

    def __init__(self, urls: list[str], backend: str):
        self.urls = [url.rstrip("/") for url in urls]
        self.path, self.series = queue_series(backend)

    def probe(self, client: httpx.Client, model: str) -> dict:
        """Readiness record of the engines, each required to serve only the model."""
        result: dict[str, Any] = {"at": now(), "engines": []}
        condition = "ready"
        for index, url in enumerate(self.urls, 1):
            item: dict[str, Any] = {"engine": f"e{index}"}
            try:
                response = client.get(url + "/v1/models")
                item["status"] = response.status_code
                item["models"] = [entry.get("id") for entry in response.json()["data"]]
                if response.status_code != 200:
                    condition = "models_unavailable"
                elif item["models"] != [model]:
                    condition = "model_mismatch"
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as error:
                item["error"] = str(error)
                condition = "probe_error"
            result["engines"].append(item)
        result["condition"] = condition
        return result

    def wait_idle(self, client: httpx.Client, timeout: float, poll_s: float = 0.25) -> dict:
        """Wait until every engine reports no running or waiting request, and return the record."""
        start = time.monotonic()
        result: dict[str, Any] = {"started_at": now(), "polls": 0}
        while True:
            queues: dict[str, float | None] = {}
            for index, url in enumerate(self.urls, 1):
                try:
                    # Each read waits at most until the deadline, so a hung engine can't hold the
                    # wait past it.
                    left = timeout - (time.monotonic() - start)
                    response = client.get(url + self.path, timeout=min(READ_S, max(left, 0.1)))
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
