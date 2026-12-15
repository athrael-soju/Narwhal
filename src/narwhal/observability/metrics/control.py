"""Metric families for demand history, consolidation evidence, role control and the decode floor."""

from __future__ import annotations

from collections.abc import Iterator, Mapping

from prometheus_client.core import Metric

from .families import counter, gauge


def render_demand(state: dict) -> Iterator[Metric]:
    """Metric families for the demand history and the decode consolidation evidence."""
    for history_field, help_text in (
        ("cells", "Retained demand history cohorts"),
        ("cell_limit", "Maximum retained demand history cohorts"),
        ("observations", "Original observations counted in demand history"),
        ("overflow_observations", "Observations coalesced after shape cardinality overflow"),
    ):
        yield gauge(
            f"narwhal_demand_history_{history_field}",
            help_text,
            [
                ({"window": name}, values[history_field])
                for name, values in (state.get("demand_history") or {}).items()
            ],
        )
    evidence = state.get("demand_evidence") or {}
    yield gauge(
        "narwhal_demand_evidence_span_seconds",
        "Elapsed span of arrival evidence retained for decode consolidation",
        [({}, float(evidence.get("span_s") or 0.0))],
    )
    yield gauge(
        "narwhal_demand_evidence_arrivals",
        "Arrival samples retained for decode consolidation",
        [({}, evidence.get("arrivals") or 0)],
    )
    yield gauge(
        "narwhal_demand_evidence_closed",
        "1 while the consolidation evidence window has closed",
        [({}, 1 if evidence.get("closed") else 0)],
    )
    yield gauge(
        "narwhal_demand_evidence_risk_age_seconds",
        "Age of the newest decode risk event (0 while none is recorded)",
        [({}, float(evidence.get("risk_age_s") or 0.0))],
    )
    yield gauge(
        "narwhal_demand_evidence_short_decode_engines",
        "Short-horizon decode demand estimate behind the rising-demand gate",
        [({}, float(evidence.get("short_decode_engines") or 0.0))],
    )
    yield gauge(
        "narwhal_demand_evidence_envelope_decode_engines",
        "Conservative decode demand envelope priced into consolidation candidates",
        [({}, float(evidence.get("envelope_decode_engines") or 0.0))],
    )
    trend_ratio = evidence.get("trend_ratio")
    if trend_ratio is not None:
        yield gauge(
            "narwhal_demand_evidence_trend_ratio",
            "Short/long decode demand ratio; consolidation refuses above 1 plus the tolerance",
            [({}, float(trend_ratio))],
        )
    gate = evidence.get("blocked_gate") or "none"
    yield gauge(
        "narwhal_demand_evidence_refused",
        "1 on the gate currently refusing decode consolidation (risk, evidence, or trend)",
        [({"gate": name}, 1 if gate == name else 0) for name in ("risk", "evidence", "trend")],
    )
    risk_events = evidence.get("risk_events") or {}
    if any(risk_events.values()):
        yield counter(
            "narwhal_demand_evidence_risk_events_total",
            "Decode risk events re-arming the consolidation evidence window, by kind",
            [({"kind": kind}, n) for kind, n in sorted(risk_events.items())],
        )


FLIP_KEYS = (
    "decode_floor:decode",
    "floor_recovery:prefill",
    "opening:prefill",
    "reactive:decode",
    "reactive:prefill",
)


def render_controller(state: dict) -> Iterator[Metric]:
    """Metric families for the role changes and the decisions of the role controller."""
    control = state.get("control") or {}
    flips = dict.fromkeys(FLIP_KEYS, 0) | (control.get("flips") or {})
    flip_samples: list[tuple[Mapping[str, str], float | int]] = []
    for key, count in sorted(flips.items()):
        by, to = key.rsplit(":", 1)
        flip_samples.append(({"to": to, "by": by}, count))

    yield counter("narwhal_flips_total", "Role changes by target pool and caller", flip_samples)
    yield counter(
        "narwhal_flip_reversals_total",
        "Role changes that put an instance back where it came from",
        [({}, control.get("flip_reversals", 0))],
    )
    yield counter(
        "narwhal_flips_refused_total",
        "Role-change attempts declined by timing, availability, pins, floors, or advisory mode",
        [({}, control.get("flips_refused", 0))],
    )
    yield gauge(
        "narwhal_controller_advisory",
        "1 while controller decisions are recorded without changing roles",
        [({}, 1.0 if control.get("advisory") else 0.0)],
    )
    decision = control.get("last_decision") or {}
    decision_counts = control.get("decisions") or {}
    decision_samples: list[tuple[Mapping[str, str], float | int]] = []
    for raw_key, value in sorted(decision_counts.items()):
        by, result = str(raw_key).rsplit(":", 1)
        decision_samples.append(({"by": by, "result": result}, float(value)))
    yield counter(
        "narwhal_controller_decisions_total",
        "Controller decisions by caller and result",
        decision_samples,
    )
    if decision:
        yield gauge(
            "narwhal_controller_proposed_engines",
            "Engine count in the most recent controller decision",
            [
                ({"role": "prefill"}, float(decision.get("prefill", 0))),
                ({"role": "decode"}, float(decision.get("decode", 0))),
            ],
        )
        yield gauge(
            "narwhal_controller_last_decision",
            "1 for the most recent controller decision and its result",
            [
                (
                    {
                        "by": str(decision.get("by", "")),
                        "reason": str(decision.get("reason", "")),
                        "result": str(decision.get("result", "")),
                    },
                    1.0,
                )
            ],
        )
        projected = (
            [
                ({"phase": "prefill"}, float(decision["projected_ttft_ratio"])),
                ({"phase": "decode"}, float(decision["projected_tpot_ratio"])),
            ]
            if (
                decision.get("projected_ttft_ratio") is not None
                and decision.get("projected_tpot_ratio") is not None
            )
            else []
        )
        yield gauge(
            "narwhal_controller_projected_slo_ratio",
            "Projected SLO ratio after the most recent proposal",
            projected,
        )
        work = []
        if decision.get("prefill_work") is not None:
            work = [
                ({"phase": "prefill"}, float(decision["prefill_work"])),
                ({"phase": "decode"}, float(decision["decode_work"])),
            ]
        yield gauge(
            "narwhal_controller_phase_work_engines",
            "Measured phase work in engine equivalents",
            work,
        )
        objective = []
        if decision.get("objective") is not None:
            objective.append(({"value": "candidate"}, float(decision["objective"])))
        if decision.get("objective_delta") is not None:
            objective.append(({"value": "improvement"}, float(decision["objective_delta"])))
        yield gauge(
            "narwhal_controller_objective",
            "Candidate pressure and improvement over the current split",
            objective,
        )
        decode_capacity = []
        if decision.get("decode_tokens_per_engine") is not None:
            decode_capacity.append(
                ({"value": "projected"}, float(decision["decode_tokens_per_engine"]))
            )
        if decision.get("decode_slo_capacity_tokens") is not None:
            decode_capacity.append(
                ({"value": "slo_capacity"}, float(decision["decode_slo_capacity_tokens"]))
            )
        if decision.get("decode_kv_capacity_tokens") is not None:
            decode_capacity.append(
                ({"value": "kv_capacity"}, float(decision["decode_kv_capacity_tokens"]))
            )
        yield gauge(
            "narwhal_controller_decode_tokens_per_engine",
            "Projected decode tokens per engine, profiled SLO capacity and KV capacity",
            decode_capacity,
        )
        decode_requests: list[tuple[dict[str, str], float]] = []
        if decision.get("decode_requests_per_engine") is not None:
            decode_requests = [({}, float(decision["decode_requests_per_engine"]))]
        yield gauge(
            "narwhal_controller_decode_requests_per_engine",
            "Projected active decode requests per engine",
            decode_requests,
        )
        decode_model: list[tuple[dict[str, str], float]] = []
        if decision.get("decode_correction") is not None:
            decode_model.append(({"value": "correction"}, float(decision["decode_correction"])))
        if decision.get("decode_profile_covered") is not None:
            decode_model.append(
                (
                    {"value": "profile_covered"},
                    1.0 if decision["decode_profile_covered"] else 0.0,
                )
            )
        yield gauge(
            "narwhal_controller_decode_model",
            "Live decode correction and measured-domain coverage",
            decode_model,
        )
    yield counter(
        "narwhal_flip_inflight_total",
        "Requests resident on an instance at the moment it was flipped",
        [
            ({"phase": phase}, (control.get("flip_inflight") or {}).get(phase, 0))
            for phase in ("prefill", "decode")
        ],
    )


def render_decode_floor(state: dict) -> Iterator[Metric]:
    """Metric families for the minimum decode engine count and its restorations."""
    floor = state.get("decode_floor") or {}
    yield gauge(
        "narwhal_decode_floor",
        "Configured minimum live decode engines",
        [({}, float(floor.get("min_decode", 1)))],
    )
    yield gauge(
        "narwhal_decode_below_floor",
        "1 while live decode capacity is below min_decode",
        [({}, 1.0 if floor.get("below_floor") else 0.0)],
    )
    yield counter(
        "narwhal_decode_floor_restorations_total",
        "Moves made to restore the live decode floor",
        [({}, float(floor.get("restoration_moves", 0)))],
    )
