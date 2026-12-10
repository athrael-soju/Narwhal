"""Metric families for request counts, admission, refusals, outcomes and SLO budgets."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field

from prometheus_client.core import Metric

from ...contracts import METRICS, current
from .families import counter, gauge, slo_label

_TOP_LEVEL = (
    "offered",
    "unsized_offered",
    "served",
    "slo_met",
    "expired",
    "failed",
    "cancelled",
    "invalid_requests",
    "unserved",
)
_ADMISSION = ("rejected", "refused")


@dataclass
class AdoptedCounts:
    """Counts adopted from a router handoff and excluded from the counters of this process."""

    exported: Mapping[str, Collection[str]] = field(default_factory=dict)
    totals: Counter[str] = field(default_factory=Counter)
    reasons: defaultdict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    risk_events: Counter[str] = field(default_factory=Counter)

    def add(
        self,
        before: dict[str, int],
        after: dict[str, int],
        reasons_before: dict[str, Counter[str]],
        reasons_after: dict[str, Counter[str]],
    ) -> None:
        """Record the counts gained by restoring a handoff."""
        for name, value in after.items():
            self.totals[name] += value - before.get(name, 0)
        for terminal, counts in reasons_after.items():
            previous = reasons_before.get(terminal, Counter())
            for reason in set(counts) | set(previous):
                self.reasons[terminal][reason] += counts[reason] - previous[reason]

    def local(self, state: dict) -> dict:
        """Router state with the adopted counts subtracted from its counters."""
        out = dict(state)
        for name in _TOP_LEVEL:
            if name in out:
                out[name] = out[name] - self.totals[name]
        if "admission" in out:
            admission = dict(out["admission"])
            for name in _ADMISSION:
                if name in admission:
                    admission[name] = admission[name] - self.totals[name]
            out["admission"] = admission
        if "outcome_reasons" in out:
            out["outcome_reasons"] = {
                terminal: {
                    reason: local
                    for reason, count in counts.items()
                    if (local := count - self.reasons[terminal][reason])
                    or reason in self.exported.get(terminal, ())
                }
                for terminal, counts in out["outcome_reasons"].items()
            }
        evidence = out.get("demand_evidence")
        if isinstance(evidence, dict) and "risk_events" in evidence:
            events = evidence["risk_events"]
            out["demand_evidence"] = {
                **evidence,
                "risk_events": {
                    kind: count - self.risk_events[kind] for kind, count in events.items()
                },
            }
        return out


def _by_reason(state: dict, terminal: str, label: str) -> list:
    return [
        ({label: reason}, count) for reason, count in state["outcome_reasons"][terminal].items()
    ]


def render_admission(state: dict) -> Iterator[Metric]:
    """Metric families for request counts, attempts, admission, queues, seats and KV handoff."""
    yield gauge(
        "narwhal_contract_info",
        "Machine-readable Narwhal metrics contract version",
        [({"contract": "metrics", "version": str(current(METRICS))}, 1)],
    )
    yield counter(
        "narwhal_served_total", "Requests completed without error", [({}, state.get("served", 0))]
    )
    yield counter(
        "narwhal_slo_met_total",
        "Requests completed within the TTFT and TPOT SLOs",
        [({}, state.get("slo_met", 0))],
    )
    for field_name, help_text in (
        (
            "offered",
            "Original completion requests received, including refused and invalid requests",
        ),
        ("unsized_offered", "Original requests terminated before input sizing"),
    ):
        yield counter(f"narwhal_{field_name}_total", help_text, [({}, state.get(field_name, 0))])
    yield counter(
        "narwhal_expired_total",
        "Original requests terminated by their admission or total deadline, by reason",
        _by_reason(state, "expired", "reason"),
    )
    serving = state.get("serving") or {}
    for field_name, help_text in (
        ("prefill_attempts", "Prefill HTTP attempts including retries"),
        ("decode_attempts", "Decode HTTP attempts including retries"),
        ("retry_attempts", "Additional prefill attempts after an original attempt failed"),
        ("retry_credits_spent", "Retry credits spent by dispatched retries"),
        ("retry_denied", "Retries denied by the shared retry quota"),
        ("served_after_retry", "Requests completed by an attempt after the first"),
        ("decode_tokens_observed", "Exact decode tokens read across all attempts when supported"),
        ("output_tokens", "Measured output tokens of completed requests"),
    ):
        yield counter(f"narwhal_{field_name}_total", help_text, [({}, serving.get(field_name, 0))])
    yield counter(
        "narwhal_attempt_failures_total",
        "Failed attempts by request phase and failure reason",
        [
            ({"phase": row["phase"], "reason": row["reason"]}, row["count"])
            for row in serving.get("attempt_failures", [])
        ],
    )
    for field_name, help_text in (
        ("http_retained", "Completion requests that use body, queue or response capacity"),
        ("http_retained_limit", "Maximum retained completion HTTP requests"),
        ("http_retained_high_water", "Largest number of retained completion HTTP requests"),
        ("retry_credits", "Retry credits currently available"),
    ):
        yield gauge(f"narwhal_{field_name}", help_text, [({}, serving.get(field_name, 0))])
    admission = state.get("admission") or {}
    for name, field_name, help_text in (
        ("admission_inflight", "inflight", "Requests with an admission seat"),
        (
            "admission_inflight_limit",
            "limit",
            "Router in-flight limit: --max-concurrent, else serving.max_connections",
        ),
        ("router_loop_lag_seconds", "loop_lag_s", "Latest router event-loop wake-up lateness"),
        (
            "request_sizing_delay_seconds",
            "sizing_delay_s",
            "Median request sizing delay over the trailing window",
        ),
        (
            "saturation_threshold_seconds",
            "saturation_threshold_s",
            "Loop lag or sizing delay at which ingress returns a saturation 429",
        ),
    ):
        yield gauge(f"narwhal_{name}", help_text, [({}, admission[field_name])])
    yield counter(
        "narwhal_media_length_estimates_total",
        "Requests with media whose prompt length the router estimated after a late engine count",
        [({}, admission.get("media_length_estimates", 0))],
    )
    yield gauge(
        "narwhal_admission_info",
        "Admission mode set by serving.admission",
        [({"mode": admission["mode"]}, 1)],
    )
    yield gauge(
        "narwhal_admission_margin",
        "Fraction serving.admission_margin adds to the TTFT budget",
        [({}, admission["margin"])],
    )
    for field_name, help_text in (
        ("queued", "Requests in the admission queue"),
        ("queue_capacity", "Capacity of the admission queue, serving.queue_capacity"),
        ("queue_high_water", "Most requests the admission queue has held"),
        ("waiting_prefill", "Requests that wait for a prefill seat"),
        ("waiting_decode", "Requests that wait for a decode seat"),
    ):
        yield gauge(
            f"narwhal_{field_name}",
            help_text,
            [({}, admission.get(field_name, 0))],
        )
    seats = (state.get("seats") or {}).get("engines") or {}
    yield gauge(
        "narwhal_engine_seats",
        "Engine seats by phase; 0 means no seat limit",
        [
            ({"iid": iid, "phase": phase}, entry.get(phase, 0))
            for iid, entry in sorted(seats.items())
            for phase in ("prefill", "decode")
        ],
    )
    handoff = state.get("handoff") or {}
    for name, field_name, help_text in (
        ("kv_lease_seconds", "kv_lease_s", "Producer KV lease from the engine's attestation"),
        (
            "handoff_bound_seconds",
            "bound_s",
            "Time after prefill completion by which decode must reach its engine",
        ),
    ):
        yield gauge(
            f"narwhal_{name}",
            help_text,
            [
                ({"iid": iid}, entry[field_name])
                for iid, entry in sorted(handoff.items())
                if entry.get(field_name) is not None
            ],
        )
    yield counter(
        "narwhal_upstream_seconds_total",
        "Summed HTTP leg duration including transfer and failed attempts; not GPU execution time",
        [
            ({"phase": phase}, value)
            for phase, value in sorted(serving.get("upstream_seconds", {}).items())
        ],
    )


def render_refusals(state: dict) -> Iterator[Metric]:
    """Metric families for refused, rejected and invalid requests."""
    yield counter(
        "narwhal_refused_total",
        "Requests refused by a projected TTFT or decode check of predictive admission, by cause",
        _by_reason(state, "refused", "cause"),
    )
    yield counter(
        "narwhal_rejected_total",
        "Requests refused with HTTP 429 for capacity or HTTP 503 for router readiness, by reason",
        _by_reason(state, "rejected", "reason"),
    )
    yield counter(
        "narwhal_standby_refusals_total",
        "Requests a standby refused while its primary controlled the fleet, for retry on the "
        "primary, by reason",
        [
            ({"reason": reason}, count)
            for reason, count in (state.get("admission") or {}).get("standby_refusals", {}).items()
        ],
    )
    yield counter(
        "narwhal_invalid_requests_total",
        "Client requests rejected as malformed or unsupported before dispatch",
        [({}, state.get("invalid_requests", 0))],
    )


def render_outcomes(state: dict) -> Iterator[Metric]:
    """Metric families for failed, cancelled and unserved requests and the attainment evidence."""
    yield counter(
        "narwhal_failed_total",
        "Requests that ended in an error, by reason",
        _by_reason(state, "failed", "reason"),
    )
    yield counter(
        "narwhal_cancelled_total",
        "Requests abandoned by their client before completion",
        [({}, state.get("cancelled", 0))],
    )
    yield counter(
        "narwhal_unserved_total",
        "Phase placements with no SLO-eligible candidate",
        [({}, state.get("unserved", 0))],
    )
    attainment = state.get("attainment") or {}
    yield gauge(
        "narwhal_attainment_evidence_covered_seconds",
        "Observed SLO outcome span, oldest bucket to now, capped at the retained span",
        [({}, float(attainment.get("covered_s", 0.0)))],
    )
    yield gauge(
        "narwhal_attainment_evidence_outcomes",
        "Outcomes of completed, refused, failed and expired requests held as SLO outcome "
        "diagnostics",
        [({}, attainment.get("outcomes", 0))],
    )
    yield gauge(
        "narwhal_attainment_evidence_buckets",
        "Time buckets that currently have SLO outcome diagnostics",
        [({}, attainment.get("buckets", 0))],
    )
    if attainment.get("pruned_buckets", 0) or attainment.get("pruned_outcomes", 0):
        yield counter(
            "narwhal_attainment_evidence_pruned_total",
            "Attainment evidence dropped after aging beyond the retained span",
            [
                ({"kind": "buckets"}, attainment.get("pruned_buckets", 0)),
                ({"kind": "outcomes"}, attainment.get("pruned_outcomes", 0)),
            ],
        )


def render_slo(state: dict) -> Iterator[Metric]:
    """Metric families for the TTFT and TPOT budgets."""
    slo = state.get("slo") or {}
    origin = str(slo.get("origin") or "configured")
    yield gauge(
        "narwhal_slo_seconds",
        "Service-level latency budget in seconds, configured or derived as origin says",
        [
            (
                {"metric": metric, "slo": slo_label(float(slo[field])), "origin": origin},
                float(slo[field]),
            )
            for metric, field in (("ttft", "ttft_s"), ("tpot", "tpot_s"))
            if slo.get(field) is not None
        ],
    )
