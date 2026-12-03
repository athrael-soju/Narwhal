"""Share fixtures and fakes across the observability tests."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest

from narwhal.observability.stack.make_targets import TargetContract, load_contract
from narwhal.observability.stack.start.services import (
    GRAFANA_IMAGE,
    PROMETHEUS_IMAGE,
    Container,
)

PROMETHEUS = "http://127.0.0.1:9090"
GRAFANA = "http://127.0.0.1:3000"
ROUTER = "http://10.0.0.1:8000"


@pytest.fixture
def router_state() -> dict[str, Any]:
    """Minimal `/narwhal/state` snapshot for `render`."""
    admission = ("inflight", "limit", "loop_lag_s", "sizing_delay_s", "saturation_threshold_s")
    return {
        "outcome_reasons": {"expired": {}, "refused": {}, "rejected": {}, "failed": {}},
        "admission": dict.fromkeys(admission, 0) | {"mode": "predictive", "margin": 0.0},
    }


@pytest.fixture
def make_container() -> Callable[..., Container]:
    """Build an inspected container, running Prometheus by default."""

    def build(**changes: Any) -> Container:
        fields = {
            "cid": "a" * 64,
            "image": PROMETHEUS_IMAGE,
            "status": "running",
            "restarting": False,
            "listener": "127.0.0.1:9090",
        }
        return Container(**(fields | changes))

    return build


@dataclass
class FakeStack:
    """Answer container reads from a script per service."""

    containers: dict[str, list[Container | None]] = field(default_factory=dict)
    protected: int = 0
    calls: list[str] = field(default_factory=list)

    def retire_others(self) -> None:
        self.calls.append("retire_others")

    def up(self) -> None:
        self.calls.append("up")

    def container(self, service: str) -> Container | None:
        readings = self.containers.get(service, [None])
        return readings.pop(0) if len(readings) > 1 else readings[0]

    def protect_grafana(self) -> None:
        self.protected += 1

    def grafana_headers(self) -> dict[str, str]:
        return {"Authorization": "Basic test"}


@pytest.fixture
def stack(make_container) -> FakeStack:
    """Fake Compose stack running Prometheus and Grafana on default listeners."""
    grafana = make_container(cid="b" * 64, image=GRAFANA_IMAGE, listener="127.0.0.1:3000")
    return FakeStack({"prometheus": [make_container()], "grafana": [grafana]})


class FakeGet:
    """Answer each GET from canned answers by URL prefix."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.urls: list[str] = []

    def __call__(
        self, url: str, timeout_s: float, *, headers: dict[str, str] | None = None
    ) -> tuple[int, str]:
        self.urls.append(url)
        for prefix in sorted(self.routes, key=len, reverse=True):
            if url.startswith(prefix):
                answer = self.routes[prefix]
                if isinstance(answer, Exception):
                    raise answer
                status, body = answer
                return status, body if isinstance(body, str) else json.dumps(body)
        raise OSError(f"connection refused: {url}")


@pytest.fixture
def dashboard_document() -> Callable[..., dict[str, Any]]:
    """Build a Grafana dashboard for the readiness check."""

    def build(router: dict[str, Any] | None = None, expr: str = 'up{instance=~"$router"}'):
        variable = {"name": "router", "includeAll": True, "allValue": ".*"}
        variable |= {"current": {"value": "$__all"}} | (router or {})
        return {
            "metadata": {"name": "narwhal-router"},
            "spec": {
                "variables": [{"spec": variable}],
                "elements": {"p": {"spec": {"targets": [{"expr": expr}]}}},
            },
        }

    return build


@pytest.fixture
def healthy_services(dashboard_document) -> dict[str, Any]:
    """HTTP answers of ready Prometheus, Grafana and renderer services."""
    return {
        f"{PROMETHEUS}/-/ready": (200, "Prometheus Server is Ready."),
        f"{PROMETHEUS}/api/v1/status/buildinfo": (200, {"data": {"version": "3.16.0"}}),
        f"{GRAFANA}/api/health": (200, {"database": "ok", "version": "13.3.2"}),
        f"{GRAFANA}/api/datasources/name/Prometheus": (
            200,
            {"type": "prometheus", "url": PROMETHEUS},
        ),
        f"{GRAFANA}/apis/dashboard.grafana.app": (200, dashboard_document()),
        "http://127.0.0.1:8081/healthz": (200, "OK\n"),
    }


@pytest.fixture
def collection() -> dict[str, Any]:
    """HTTP answers for one collected router and engine."""
    router = {"scrapePool": "narwhal-router", "scrapeUrl": f"{ROUTER}/metrics", "health": "up"}
    engine = {"scrapePool": "engines", "scrapeUrl": "http://10.0.1.1:8000/metrics"}
    engine |= {"health": "up", "labels": {"iid": "e0"}}
    ready = [{"metric": {"instance": "10.0.0.1:8000"}, "value": [0, "1"]}]
    return {
        f"{PROMETHEUS}/api/v1/targets": (200, {"data": {"activeTargets": [router, engine]}}),
        f"{ROUTER}/narwhal/targets": (
            200,
            [{"targets": ["10.0.1.1:8000"], "labels": {"iid": "e0"}}],
        ),
        f"{PROMETHEUS}/api/v1/query": (200, {"data": {"result": ready}}),
    }


@pytest.fixture
def fake_get() -> type[FakeGet]:
    """Provide the fake HTTP GET class."""
    return FakeGet


@pytest.fixture
def single_router() -> TargetContract:
    """Target contract of a single router."""
    return load_contract([ROUTER])


class Clock:
    """Fake monotonic clock, advanced by its `sleep`."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> Clock:
    """Fake clock at zero."""
    return Clock()
