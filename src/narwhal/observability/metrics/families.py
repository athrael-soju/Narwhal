"""Metric families built, served and read with `prometheus-client`."""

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
Samples = Iterable[tuple[Mapping[str, str], float]]

# Histogram bucket edges as fractions of the SLO.
_SLO_FRACTIONS = (0.025, 0.05, 0.1, 0.2, 0.35, 0.5, 0.7, 1.0, 1.5, 3.0, 10.0)

# The library's histograms export a `_created` series each, which the metrics contract leaves out.
disable_created_metrics()


def gauge(name: str, help_text: str, samples: Samples) -> GaugeMetricFamily:
    """Return a gauge family with one series per labelled sample."""
    family = GaugeMetricFamily(name, help_text)
    for labels, value in samples:
        family.add_sample(name, dict(labels), value)
    return family


def counter(name: str, help_text: str, samples: Samples) -> CounterMetricFamily:
    """Return a counter family with one series per labelled sample; `name` ends in `_total`."""
    if not name.endswith("_total"):
        raise ValueError(f"counter {name} must end in _total")
    family = CounterMetricFamily(name, help_text)
    for labels, value in samples:
        family.add_sample(name, dict(labels), value)
    return family


def buckets_for(slo_s: float) -> tuple[float, ...]:
    """Scale histogram edges to an SLO in seconds."""
    return tuple(round(f * slo_s, 6) for f in _SLO_FRACTIONS)


def slo_label(slo_s: float) -> str:
    """Label value naming the target that scaled a histogram's edges."""
    return f"{slo_s:g}"


def slo_histogram(name: str, help_text: str, slo_s: float, labels: Iterable[str] = ()) -> Histogram:
    """Return an unregistered histogram whose edges scale with `slo_s`.

    Its series carry `labels` and then `slo`, the target that `slo_label` names.
    """
    return Histogram(name, help_text, (*labels, "slo"), buckets=buckets_for(slo_s), registry=None)


class _Snapshot(Collector):
    def __init__(self, collect: Callable[[], Iterable[Metric]]) -> None:
        self._collect = collect

    def collect(self) -> Iterable[Metric]:
        return self._collect()


def registry(collect: Callable[[], Iterable[Metric]]) -> CollectorRegistry:
    """Return a registry that calls `collect` for its families at each scrape."""
    found = CollectorRegistry()
    found.register(_Snapshot(collect))
    return found


def text(found: CollectorRegistry) -> bytes:
    """Return the registry's families in the Prometheus text format, served as `CONTENT_TYPE`."""
    return generate_latest(found)


class _Exposition:
    def __init__(self, collect: Callable[[], Awaitable[Iterable[Metric]]]) -> None:
        self._collect = collect

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        found = list(await self._collect())
        app = make_asgi_app(registry(lambda: found), disable_compression=True)
        await app(scope, receive, send)


def add_metrics_route(app: Any, collect: Callable[[], Awaitable[Iterable[Metric]]]) -> None:
    """Serve the families `collect` returns at the Starlette app's `GET /metrics`.

    The library answers in the Prometheus text format, or in OpenMetrics when the scrape's
    `Accept` header asks for it.
    """
    # A mount answers `/metrics` with a redirect to `/metrics/`. A route calls a function
    # endpoint with the request alone, so the endpoint is an object.
    app.add_route("/metrics", _Exposition(collect), methods=["GET"])


def samples(document: str) -> list[Sample]:
    """Return the samples of a Prometheus text document, skipping the lines the parser refuses.

    Each value is a float, where the parser reads an integer as an int.
    """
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
    """Return the values of `name`'s samples whose labels include every one of `labels`."""
    wanted = (labels or {}).items()
    return [
        sample.value
        for sample in found
        if sample.name == name and all(sample.labels.get(k) == v for k, v in wanted)
    ]
