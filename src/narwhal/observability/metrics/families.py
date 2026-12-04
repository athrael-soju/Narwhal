"""Metric families built, served and read with prometheus-client."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any

from prometheus_client import (
    CONTENT_TYPE_PLAIN_0_0_4,
    CollectorRegistry,
    Histogram,
    disable_created_metrics,
    generate_latest,
    make_asgi_app,
)
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric
from prometheus_client.parser import text_string_to_metric_families
from prometheus_client.registry import Collector
from prometheus_client.samples import Sample

CONTENT_TYPE = CONTENT_TYPE_PLAIN_0_0_4
# FastAPI 0.142 and later trace, measure and log every request through OpenTelemetry unless told
# not to. Narwhal serves its metrics through prometheus-client and exports no OpenTelemetry data.
# FastAPI releases without native telemetry keep the setting in FastAPI.extra.
FASTAPI_TELEMETRY_OFF = {"tracing": False, "metrics": False, "logs": False}
Samples = Iterable[tuple[Mapping[str, str], float]]

_SLO_FRACTIONS = (0.025, 0.05, 0.1, 0.2, 0.35, 0.5, 0.7, 1.0, 1.5, 3.0, 10.0)

# A library histogram exports a `_created` series, which the metrics contract leaves out.
disable_created_metrics()


def gauge(name: str, help_text: str, samples: Samples) -> GaugeMetricFamily:
    """Gauge family with one series for each labelled sample."""
    family = GaugeMetricFamily(name, help_text)
    for labels, value in samples:
        family.add_sample(name, dict(labels), value)
    return family


def counter(name: str, help_text: str, samples: Samples) -> CounterMetricFamily:
    """Counter family with one series for each labelled sample, named with a `_total` suffix."""
    if not name.endswith("_total"):
        raise ValueError(f"counter {name} must end in _total")
    family = CounterMetricFamily(name, help_text)
    for labels, value in samples:
        family.add_sample(name, dict(labels), value)
    return family


def buckets_for(slo_s: float) -> tuple[float, ...]:
    """Histogram bucket edges at fixed fractions of an SLO target."""
    return tuple(round(f * slo_s, 6) for f in _SLO_FRACTIONS)


def slo_label(slo_s: float) -> str:
    """Value of the slo label for an SLO target."""
    return f"{slo_s:g}"


def slo_histogram(name: str, help_text: str, slo_s: float, labels: Iterable[str] = ()) -> Histogram:
    """Unregistered histogram with the buckets and the slo label of an SLO target."""
    return Histogram(name, help_text, (*labels, "slo"), buckets=buckets_for(slo_s), registry=None)


class _Snapshot(Collector):
    def __init__(self, collect: Callable[[], Iterable[Metric]]) -> None:
        self._collect = collect

    def collect(self) -> Iterable[Metric]:
        return self._collect()


def registry(collect: Callable[[], Iterable[Metric]]) -> CollectorRegistry:
    """Registry that collects its families from a callable at each scrape."""
    found = CollectorRegistry()
    found.register(_Snapshot(collect))
    return found


def text(found: CollectorRegistry) -> bytes:
    """Families of a registry in the Prometheus text format."""
    return generate_latest(found)


class _Exposition:
    def __init__(self, collect: Callable[[], Awaitable[Iterable[Metric]]]) -> None:
        self._collect = collect

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        found = list(await self._collect())
        app = make_asgi_app(registry(lambda: found), disable_compression=True)
        await app(scope, receive, send)


def add_metrics_route(app: Any, collect: Callable[[], Awaitable[Iterable[Metric]]]) -> None:
    """Serve the collected families at GET /metrics of a Starlette app."""
    # Starlette redirects a mount at /metrics to /metrics/ and gives a function route no ASGI scope.
    app.add_route("/metrics", _Exposition(collect), methods=["GET"])


def samples(document: str) -> list[Sample]:
    """Samples of every readable line in Prometheus text, each with a float value."""
    found: list[Sample] = []
    for line in document.splitlines():
        try:
            for family in text_string_to_metric_families(line):
                found += [sample._replace(value=float(sample.value)) for sample in family.samples]
        except ValueError:
            continue
    return found


def values(
    found: Iterable[Sample], name: str, labels: Mapping[str, str] | None = None
) -> list[float]:
    """Values of the samples with a metric name and every wanted label."""
    wanted = (labels or {}).items()
    return [
        sample.value
        for sample in found
        if sample.name == name and all(sample.labels.get(k) == v for k, v in wanted)
    ]
