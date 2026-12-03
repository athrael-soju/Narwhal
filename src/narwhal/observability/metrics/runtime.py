"""Router readiness, monitoring, engine lifecycle and membership metrics."""

from __future__ import annotations

from collections.abc import Iterator

from prometheus_client.core import Metric

from .families import counter, gauge

# The `/narwhal/state` `ha.role` values: the active router holds the lease, a standby shadows it,
# and a fenced router can do neither.
ROUTER_ROLES = ("active", "standby", "fenced")


def render_runtime(state: dict) -> Iterator[Metric]:
    """Render router readiness and runtime status."""
    ha = state.get("ha") or {}
    yield gauge(
        "narwhal_router_ready",
        "1 while this router may admit new traffic",
        [({}, 1 if ha.get("ready", True) else 0)],
    )
    yield gauge(
        "narwhal_router_lease_epoch",
        "Current router lease epoch, or zero when fencing is disabled",
        [({}, ha.get("epoch", 0))],
    )
    role = ha.get("role", "active")
    yield gauge(
        "narwhal_router_role",
        "1 on the router's lease role: active, standby or fenced",
        [({"role": name}, 1 if name == role else 0) for name in ROUTER_ROLES],
    )
    monitoring = state.get("monitoring") or {}
    yield gauge(
        "narwhal_monitoring_degraded",
        "1 while repeated monitoring-pass failures fence new admissions",
        [({}, 1 if monitoring.get("degraded") else 0)],
    )
    yield gauge(
        "narwhal_monitoring_core_consecutive_failures",
        "Consecutive monitoring passes in which any stage failed",
        [({}, monitoring.get("core_consecutive", 0))],
    )
    yield counter(
        "narwhal_monitoring_core_failures_total",
        "Total monitoring passes in which any stage failed",
        [({}, monitoring.get("core_failures", 0))],
    )
    for field_name, help_text in (
        ("event_loop_lag_s", "Delay beyond the latest scheduled monitoring deadline"),
        (
            "event_loop_lag_high_water_s",
            "Largest monitoring deadline delay observed by this router process",
        ),
    ):
        yield gauge(
            f"narwhal_{field_name.removesuffix('_s')}_seconds",
            help_text,
            [({}, monitoring.get(field_name, 0.0))],
        )
    yield counter(
        "narwhal_event_loop_busy_seconds_total",
        "Event-loop thread CPU seconds since the monitoring loop started",
        [({}, monitoring.get("event_loop_busy_s", 0.0))],
    )
    monitoring_stages = monitoring.get("stages") or {}
    yield counter(
        "narwhal_monitoring_stage_failures_total",
        "Monitoring stage failures, by stage",
        [
            ({"stage": name}, record.get("failures", 0))
            for name, record in sorted(monitoring_stages.items())
        ],
    )
    yield gauge(
        "narwhal_monitoring_stage_consecutive_failures",
        "Current consecutive failure streak of one monitoring stage",
        [
            ({"stage": name}, record.get("consecutive", 0))
            for name, record in sorted(monitoring_stages.items())
        ],
    )
    lifecycle = state.get("lifecycle") or {}
    lifecycle_engines = lifecycle.get("engines") or {}
    yield gauge(
        "narwhal_engine_draining",
        "1 while an operator drain excludes the engine from new placement",
        [
            ({"iid": iid}, 1 if entry.get("draining") else 0)
            for iid, entry in lifecycle_engines.items()
        ],
    )
    yield gauge(
        "narwhal_engine_leaving",
        "1 while a removal drains the engine before it leaves the membership",
        [
            ({"iid": iid}, 1 if entry.get("leaving") else 0)
            for iid, entry in lifecycle_engines.items()
        ],
    )
    yield gauge(
        "narwhal_engine_ready_to_stop",
        "1 after a drained engine has no resident work and a recorded process identity",
        [
            ({"iid": iid}, 1 if entry.get("ready_to_stop") else 0)
            for iid, entry in lifecycle_engines.items()
        ],
    )
    yield gauge(
        "narwhal_engine_lifecycle_state",
        "1 for the engine's current lifecycle state",
        [
            ({"iid": iid, "state": entry.get("state", "active")}, 1)
            for iid, entry in lifecycle_engines.items()
        ],
    )


def render_membership(state: dict) -> Iterator[Metric]:
    """Render the membership generation and the join and leave outcomes since process start."""
    membership = state.get("membership") or {}
    yield gauge(
        "narwhal_membership_generation",
        "Generation of the engine membership snapshot this router serves",
        [({}, membership.get("generation", 0))],
    )
    # The state lists every outcome from startup; increase() skips a series' first sample.
    for kind, help_text in (
        ("joins", "Engine joins since router start, by outcome"),
        ("leaves", "Engine removals since router start, by outcome"),
    ):
        yield counter(
            f"narwhal_engine_{kind}_total",
            help_text,
            [
                ({"outcome": outcome}, count)
                for outcome, count in (membership.get(kind) or {}).items()
            ],
        )
