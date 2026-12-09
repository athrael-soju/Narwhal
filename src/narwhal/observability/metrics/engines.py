"""Metric families for engine roles, health, availability, load and request counts."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence

from prometheus_client.core import Metric

from ...scheduling.availability import EJECTION_CAUSES, READMISSION_EVIDENCE
from .families import counter, gauge


def render_roles(state: dict) -> Iterator[Metric]:
    """Metric families for the role of each engine."""
    yield gauge(
        "narwhal_instance_role",
        "Role of each engine (1 = in this role). While the prefill pool is empty, each decode "
        "engine also has a prefill series",
        [
            ({"iid": iid, "role": role}, 1)
            for role in ("prefill", "decode")
            for iid in state.get("pools", {}).get(role, [])
        ]
        + (
            [
                ({"iid": iid, "role": "prefill"}, 1)
                for iid in state.get("pools", {}).get("decode", [])
            ]
            if not state.get("pools", {}).get("prefill")
            else []
        ),
    )


def render_health(state: dict) -> Iterator[Metric]:
    """Metric families for probation and the drift windows of each engine."""
    yield gauge(
        "narwhal_probation_instances",
        "Engines the drift instrument has deprioritized",
        [({"iid": iid}, 1) for iid in state.get("probation", [])],
    )
    health = state.get("health") or {}
    yield counter(
        "narwhal_health_windows_scored_total",
        "Drift windows that collected enough observations to reach a verdict",
        [({"iid": iid}, v.get("scored", 0)) for iid, v in sorted(health.items())],
    )
    yield counter(
        "narwhal_health_windows_undersampled_total",
        "Drift windows that dropped gathered evidence too sparse to score",
        [({"iid": iid}, v.get("undersampled", 0)) for iid, v in sorted(health.items())],
    )
    yield gauge(
        "narwhal_health_prefill_paused",
        "Decode drift evidence paused until fresh gaps without local prefill interference",
        [({"iid": iid}, int(v.get("prefill_paused", False))) for iid, v in sorted(health.items())],
    )
    yield counter(
        "narwhal_health_prefill_pauses_total",
        "Times local prefill interference restarted decode drift evidence",
        [({"iid": iid}, v.get("prefill_pauses", 0)) for iid, v in sorted(health.items())],
    )


def render_availability(state: dict) -> Iterator[Metric]:
    """Metric families for ejections, quarantine, holds, the breaker and the prefill floor."""
    yield gauge(
        "narwhal_ejected_instances",
        "Instances the breaker currently keeps out of scheduling and both loads",
        [({}, len(state.get("ejected", [])))],
    )
    yield gauge(
        "narwhal_ejected",
        "1 while this instance is ejected",
        [({"iid": iid}, 1) for iid in state.get("ejected", [])],
    )
    yield gauge(
        "narwhal_engine_quarantined",
        "1 while a failure quarantine or inference-probe hold excludes the engine from placement",
        [({"iid": iid}, 1) for iid in state.get("quarantined", [])],
    )
    holds = state.get("holds") or {}
    yield gauge(
        "narwhal_engine_held",
        "1 while a hold of this kind, timed quarantine or inference, excludes the engine",
        [
            ({"iid": row.get("iid", ""), "kind": kind}, 1)
            for kind in ("timed", "inference")
            for row in holds.get(kind, [])
        ],
    )
    breaker = state.get("breaker") or {}
    members = sorted(breaker.get("failures") or {})
    yield _count_family(
        breaker,
        "ejections",
        "narwhal_engine_ejections_total",
        "Engine ejections since router start or engine join, by cause",
        ("iid", "cause"),
        zeros=[(iid, cause) for iid in members for cause in EJECTION_CAUSES],
    )
    yield _count_family(
        breaker,
        "hold_starts",
        "narwhal_engine_hold_starts_total",
        "Placement holds started since router start or engine join, by hold kind",
        ("iid", "kind"),
    )
    yield _count_family(
        breaker,
        "hold_ends",
        "narwhal_engine_hold_ends_total",
        "Placement holds ended since router start or engine join, by hold kind and cause",
        ("iid", "kind", "cause"),
    )
    yield _count_family(
        breaker,
        "probes",
        "narwhal_engine_probes_total",
        "Engine verification probe outcomes since router start or engine join, by probe kind",
        ("iid", "kind", "outcome"),
    )
    yield _count_family(
        breaker,
        "readmissions",
        "narwhal_engine_readmissions_total",
        (
            "Ejected engines returned to placement since router start or engine join, "
            "by recovery evidence"
        ),
        ("iid", "evidence"),
        zeros=[(iid, evidence) for iid in members for evidence in READMISSION_EVIDENCE],
    )
    streak_samples: list[tuple[Mapping[str, str], float | int]] = [
        ({"iid": iid, "class": klass}, count)
        for iid, row in sorted((breaker.get("failures") or {}).items())
        for klass, count in sorted(row.items())
    ]
    yield gauge(
        "narwhal_engine_breaker_streak",
        "Consecutive engine failures held against one engine, by breaker class",
        streak_samples,
    )
    yield gauge(
        "narwhal_engine_breaker_verifying",
        "1 while this engine has a breaker verification probe in flight, by kind",
        [
            ({"iid": v.get("iid", ""), "kind": v.get("kind", "")}, 1)
            for v in breaker.get("verifying", [])
        ],
    )
    floor = state.get("below_floor") or {}
    yield gauge(
        "narwhal_prefill_below_floor",
        "1 while the live prefill pool is below min_prefill",
        [({}, 1 if floor.get("active") else 0)],
    )
    yield counter(
        "narwhal_prefill_below_floor_events_total",
        "Prefill floor breaches",
        [({}, floor.get("breaches", 0))],
    )
    yield counter(
        "narwhal_prefill_below_floor_seconds_total",
        "Seconds spent below the prefill floor",
        [({}, floor.get("cumulative_s", 0.0))],
    )


def _count_family(
    breaker: Mapping,
    key: str,
    name: str,
    help_text: str,
    labels: tuple[str, ...],
    *,
    zeros: Sequence[tuple[str, ...]] = (),
) -> Metric:
    """Counter family of one kind of breaker count rows."""
    counts: dict[tuple[str, ...], float | int] = dict.fromkeys(zeros, 0)
    for row in breaker.get(key, []):
        counts[tuple(str(row.get(label, "")) for label in labels)] = row.get("count", 0)
    return counter(
        name,
        help_text,
        [
            (dict(zip(labels, values, strict=True)), count)
            for values, count in sorted(counts.items())
        ],
    )


def render_work(state: dict) -> Iterator[Metric]:
    """Metric families for the size and load of each pool and the requests on each engine."""
    yield gauge(
        "narwhal_pool_instances",
        "Instances in each pool",
        [({"role": r}, len(ids)) for r, ids in sorted(state.get("pools", {}).items())],
    )
    yield gauge(
        "narwhal_pool_load",
        "Pool load as a ratio against its own SLO target",
        [({"role": r}, v) for r, v in sorted(state.get("load", {}).items())],
    )
    yield gauge(
        "narwhal_resident_requests",
        "Requests resident on each instance",
        [
            ({"iid": iid, "phase": phase}, v[phase])
            for iid, v in sorted(state.get("resident", {}).items())
            for phase in ("prefill", "decode")
        ],
    )


def render_requests(requests: Mapping[str, int]) -> Iterator[Metric]:
    """Metric families for the requests sent to each engine."""
    yield counter(
        "narwhal_engine_requests_total",
        (
            "Requests the router has sent to each engine since it started or the engine joined, "
            "including its probes"
        ),
        [({"iid": iid}, count) for iid, count in sorted(requests.items())],
    )
