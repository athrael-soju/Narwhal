"""The router's metric families, in the order `/metrics` exports them."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping

from prometheus_client import Histogram
from prometheus_client.core import Metric

from .control import render_controller, render_decode_floor, render_demand
from .engines import (
    render_availability,
    render_health,
    render_requests,
    render_roles,
    render_work,
)
from .runtime import render_membership, render_runtime
from .traffic import (
    AdoptedCounts,
    render_admission,
    render_outcomes,
    render_refusals,
    render_slo,
)


def render(
    state: dict,
    histograms: Iterable[Histogram] = (),
    requests: Mapping[str, int] | None = None,
    adopted: AdoptedCounts | None = None,
) -> Iterator[Metric]:
    """Yield the families of a `/narwhal/state` snapshot, the histograms and the request counts.

    With `adopted`, the request counters leave out the totals a state handoff added.
    """
    if adopted is not None:
        state = adopted.local(state)
    yield from render_admission(state)
    yield from render_runtime(state)
    yield from render_membership(state)
    yield from render_roles(state)
    yield from render_refusals(state)
    yield from render_health(state)
    yield from render_outcomes(state)
    yield from render_demand(state)
    yield from render_availability(state)
    yield from render_controller(state)
    yield from render_work(state)
    if requests is not None:
        yield from render_requests(requests)
    yield from render_slo(state)
    for histogram in histograms:
        yield from histogram.collect()
    yield from render_decode_floor(state)
