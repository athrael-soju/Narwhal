"""Fixtures for the observability tests: router state, fake stack, fake HTTP GET and fake clock."""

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
    """Smallest router state that the metrics renderer accepts."""
    admission = ("inflight", "limit", "loop_lag_s", "sizing_delay_s", "saturation_threshold_s")
    return {
        "outcome_reasons": {"expired": {}, "refused": {}, "rejected": {}, "failed": {}},
        "admission": dict.fromkeys(admission, 0) | {"mode": "predictive", "margin": 0.0},
    }


@pytest.fixture
def make_container() -> Callable[..., Container]:
    """Builder for running Prometheus containers."""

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
    """Fake stack that records its calls and replays scripted container readings."""

    containers: dict[str, list[Container | None]] = field(default_factory=dict)
    protected: int = 0
    calls: list[str] = field(default_factory=list)

    def retire_others(self) -> None:
        """Record the call."""
        self.calls.append("retire_others")

    def up(self) -> None:
        """Record the call."""
        self.calls.append("up")

    def container(self, service: str) -> Container | None:
        """Next scripted reading of a service container, with the last reading repeated."""
        readings = self.containers.get(service, [None])
        return readings.pop(0) if len(readings) > 1 else readings[0]

    def protect_grafana(self) -> None:
        """Count the call."""
        self.protected += 1

    def grafana_headers(self) -> dict[str, str]:
        """Fixed authorization header."""
        return {"Authorization": "Basic test"}


@pytest.fixture
def stack(make_container) -> FakeStack:
    """Fake stack with a running Prometheus container and a running Grafana container."""
    grafana = make_container(cid="b" * 64, image=GRAFANA_IMAGE, listener="127.0.0.1:3000")
    return FakeStack({"prometheus": [make_container()], "grafana": [grafana]})


class FakeGet:
    """Fake HTTP GET that selects the response to a URL by its longest matching route prefix.

    A response is a status and body, an exception to raise, or a function that returns either.
    """

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.urls: list[str] = []
        self.headers: dict[str, dict[str, str]] = {}

    def __call__(
        self, url: str, timeout_s: float, *, headers: dict[str, str] | None = None
    ) -> tuple[int, str]:
        """Answer a GET from the longest route prefix that matches."""
        self.urls.append(url)
        self.headers[url] = dict(headers or {})
        for prefix in sorted(self.routes, key=len, reverse=True):
            if url.startswith(prefix):
                answer = self.routes[prefix]
                if callable(answer):
                    answer = answer()
                if isinstance(answer, Exception):
                    raise answer
                status, body = answer
                return status, body if isinstance(body, str) else json.dumps(body)
        raise OSError(f"connection refused: {url}")


@pytest.fixture
def dashboard_document() -> Callable[..., dict[str, Any]]:
    """Builder for dashboard documents that pass the dashboard contract by default."""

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
    """Routes of a healthy Prometheus, Grafana and image renderer."""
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
    """Routes of a Prometheus that scrapes one ready router and one engine."""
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
    """Class of the fake HTTP GET."""
    return FakeGet


@pytest.fixture
def single_router() -> TargetContract:
    """Target contract of a single router."""
    return load_contract([ROUTER])


class Clock:
    """Fake monotonic clock, advanced by its sleep."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        """Current time."""
        return self.now

    def sleep(self, seconds: float) -> None:
        """Move the clock forward."""
        self.now += seconds


@pytest.fixture
def clock() -> Clock:
    """Fake clock at t=0 s."""
    return Clock()
