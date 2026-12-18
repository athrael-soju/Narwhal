"""Metric and alert reference pages rendered from the metric families and the alert rule file."""

from __future__ import annotations

import argparse
import copy
import inspect
import json
import re
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for entry in (ROOT, ROOT / "src"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import yaml
from prometheus_client.core import Metric

from tools.maintenance.http_reference import router_app
from tools.maintenance.http_reference_pages import table
from tools.maintenance.markdown_spans import outside_code

# Metric names, settings, routes, options, commands and alert names in help and alert text.
LITERAL = re.compile(
    r"(?<![\w`/.:$-])("
    r"narwhal_[a-z0-9_]+(?:\{[^}`]*\})?"
    r"|[a-z_]+\.[a-z_][a-z_.]*[a-z_]"
    r"|[a-z]+_[a-z0-9_]*[a-z0-9]"
    r"|/[a-z][a-z0-9_/{}-]*[a-z0-9_}]"
    r"|--[a-z][a-z-]*[a-z]"
    r"|narwhal (?:deploy|dev|fleet) [a-z]+(?: --[a-z][a-z-]*(?:[ =][a-z0-9][\w.:/-]*)?)*"
    r"|Narwhal(?!Fleet\b)[A-Z][A-Za-z]+"
    r"|(?<=: |, )[a-z][a-z_]*(?= means )"
    r"|(?<=and )[a-z][a-z_]*(?= means )"
    r")(?![\w`])"
)

__all__ = [
    "ALERTS",
    "PAGES",
    "Alert",
    "Family",
    "MetricPage",
    "Section",
    "alerts",
    "families",
    "main",
    "page_families",
    "render",
    "render_alerts",
    "section_families",
    "sources",
]

DESCRIPTION = "Write the metric and alert reference pages under docs/ from the code."

DOCS = ROOT / "docs"
SCRIPT = "tools/maintenance/telemetry_reference.py"
ALERT_RULES = ROOT / "src/narwhal/observability/stack/prometheus-alerts.yml"
HEADER = ("Metric", "Type", "Labels", "Description")


@dataclass(frozen=True)
class Family:
    """Name, type, label names and help text of one metric family."""

    name: str
    type: str
    labels: tuple[str, ...]
    help: str


@dataclass(frozen=True)
class Section:
    """Hand-written heading and text of one metric table, and the source it lists.

    `source` names an entry of the sources that the fixture renders. A section with a
    `pattern` lists the families of the source whose whole name matches it. A section without
    one lists the families that no pattern of the page claims.
    """

    heading: str
    text: str
    source: str
    pattern: str = ""


@dataclass(frozen=True)
class MetricPage:
    """Hand-written parts of one metric page and the sections that it lists."""

    path: str
    title: str
    description: str
    intro: str
    sections: tuple[Section, ...]


@dataclass(frozen=True)
class Alert:
    """Name, expression, duration, severity, summary and description of one alert rule."""

    name: str
    expr: str
    duration: str
    severity: str
    summary: str
    description: str


@dataclass(frozen=True)
class AlertPage:
    """Hand-written parts of the alert page.

    `groups` pairs what failed with the names of the alerts that report it, for the rule table.
    """

    path: str
    title: str
    description: str
    intro: str
    after: str
    groups: tuple[tuple[str, tuple[str, ...]], ...] = ()


DASHBOARD = "[Reading the dashboard](../../observe/dashboard.md)"
ROUTER = "The router serves these metrics in Prometheus text format at `/metrics`."

PAGES = (
    MetricPage(
        path="reference/telemetry/traffic-metrics.md",
        title="Traffic metrics",
        description=(
            "Every request, admission, refusal, outcome, latency histogram and SLO budget metric "
            "of the router, with its type, labels and description."
        ),
        intro=(
            "These metrics count completion requests: each request that the router receives, "
            "how it ended, the engine attempts that it took, the queues that it waited in and "
            f"its latency against the SLO. {ROUTER} For the Grafana panels, see {DASHBOARD}."
        ),
        sections=(
            Section(
                "Request outcomes",
                "`narwhal_offered_total` counts every original request except the requests a "
                "standby refuses for retry on its primary, which `narwhal_standby_refusals_total` "
                "counts. The other counters split "
                "the requests by outcome: completed, invalid, refused before dispatch, failed, "
                "expired or cancelled by the client.",
                "traffic",
                "narwhal_(offered|unsized_offered|served|slo_met|served_after_retry|refused|"
                "rejected|standby_refusals|invalid_requests|failed|expired|cancelled)_total",
            ),
            Section(
                "Attempts, retries and tokens",
                "One request can take more than one prefill attempt. These metrics count the "
                "HTTP attempts on the engines, the retry quota and the tokens read.",
                "traffic",
                "narwhal_(prefill_attempts|decode_attempts|retry_attempts|retry_credits_spent|"
                "retry_denied|attempt_failures|upstream_seconds|decode_tokens_observed|"
                "output_tokens)_total|narwhal_retry_credits",
            ),
            Section(
                "Admission and queues",
                "",
                "traffic",
                "narwhal_(http_retained.*|admission_.*|router_loop_lag_seconds|"
                "request_sizing_delay_seconds|media_length_estimates_total|"
                "saturation_threshold_seconds|queued|queue_.*|"
                "waiting_.*|engine_seats|seat_seconds)",
            ),
            Section(
                "Placement and KV handoff",
                "",
                "traffic",
                "narwhal_(unserved_total|kv_lease_seconds|handoff_bound_seconds)",
            ),
            Section("SLO, latency and contract version", "", "traffic"),
        ),
    ),
    MetricPage(
        path="reference/telemetry/control-metrics.md",
        title="Role control metrics",
        description=(
            "Every role change, controller decision, demand evidence and decode floor metric of "
            "the router, with its type, labels and description."
        ),
        intro=(
            "A controller decision is a split of the engines between prefill and decode that "
            "the role controller evaluated, with the result `applied`, `held`, `blocked` or "
            "`advisory`. A role change is one engine that moved to the other pool. A decision "
            "changes roles only with the result `applied`. `narwhal_flips_total` also counts "
            "the role changes that restore a role floor and those of the "
            "[opening split](../../concepts/role-control.md#opening-split), each under its own "
            "`by` value.\n\n"
            + table(
                ("Question", "Metric"),
                (
                    "What did the controller decide, and how often?",
                    "`narwhal_controller_decisions_total` by `result`, and "
                    "`narwhal_controller_last_decision` for the latest decision and its `reason`",
                ),
                (
                    "Did a role change?",
                    "`narwhal_flips_total` by target pool `to` and caller `by`",
                ),
                (
                    "Was a role change declined?",
                    "`narwhal_flips_refused_total`",
                ),
                (
                    "Does the controller only record its decisions?",
                    "`narwhal_controller_advisory`",
                ),
            )
            + f"\n\n{ROUTER} For how the controller decides, see [Role "
            "control](../../concepts/role-control.md)."
        ),
        sections=(
            Section("Controller decisions", "", "control", "narwhal_controller_.*"),
            Section("Role changes", "", "control", "narwhal_flips?_.*"),
            Section("Decode floor", "", "control", "narwhal_decode_.*"),
            Section(
                "Demand evidence",
                "These metrics report the evidence that gates a move of an engine from decode "
                "to prefill. See [Demand "
                "evidence](../../concepts/role-control.md#demand-evidence).",
                "control",
            ),
        ),
    ),
    MetricPage(
        path="reference/telemetry/engine-metrics.md",
        title="Engine and runtime metrics",
        description=(
            "Every engine role, pool, health, availability, lifecycle, membership and router "
            "lease metric of the router, with its type, labels and description."
        ),
        intro=(
            f"{ROUTER} Start from the component under investigation:\n\n"
            + table(
                ("Investigating", "Section"),
                (
                    "The role of an engine, the size and load of a pool",
                    "[Roles and pools](#roles-and-pools)",
                ),
                (
                    "An engine on probation, ejected or held out of placement",
                    "[Health, ejections and holds](#health-ejections-and-holds)",
                ),
                (
                    "Which router is active, standby or fenced, and whether it admits traffic",
                    "[Router lease](#router-lease)",
                ),
                (
                    "Failing monitoring passes and event-loop delay of a router",
                    "[Monitoring loop](#monitoring-loop)",
                ),
                (
                    "A drain, a removal or a join of an engine",
                    "[Lifecycle and membership](#lifecycle-and-membership)",
                ),
            )
            + "\n\nFor how the router excludes and readmits engines, see [Engine "
            "health](../../concepts/engine-health.md)."
        ),
        sections=(
            Section(
                "Roles and pools",
                "",
                "engines",
                "narwhal_(instance_role|pool_.*|resident_requests|engine_requests_total|"
                "prefill_below_floor.*)",
            ),
            Section("Health, ejections and holds", "", "engines"),
            Section("Router lease", "", "runtime", "narwhal_router_.*"),
            Section("Monitoring loop", "", "runtime", "narwhal_(monitoring|event_loop)_.*"),
            Section("Lifecycle and membership", "", "runtime"),
        ),
    ),
    MetricPage(
        path="reference/telemetry/process-metrics.md",
        title="Deployment and process metrics",
        description=(
            "The deployment status, restart count, witness, endpoint picker and tool progress "
            "metrics, with the process that serves each."
        ),
        intro=(
            table(
                ("Producer", "Scrape endpoint", "Metrics"),
                (
                    "Router",
                    "`/metrics` of the router",
                    "[Deployment status](#deployment-status), [Restart counts](#restart-counts)",
                ),
                (
                    "Attestation sidecar",
                    "`/metrics` of the sidecar",
                    "[Restart counts](#restart-counts)",
                ),
                ("`narwhal-witness`", "`/metrics` of the witness", "[Witness](#witness)"),
                (
                    "Endpoint picker",
                    "`/metrics` on its `--metrics-port`, 9090 by default",
                    "[Endpoint picker](#endpoint-picker)",
                ),
                (
                    "`narwhal-check` and live `narwhal-profile`",
                    "`/metrics` of the address in `--metrics-url` or `NARWHAL_TOOL_METRICS_URL`",
                    "[Tool progress](#tool-progress)",
                ),
            )
            + "\n\nFor the other router metrics, see [Traffic metrics](traffic-metrics.md), "
            "[Role control metrics](control-metrics.md) and [Engine and runtime "
            "metrics](engine-metrics.md). For the scrape setup, see [Setting up "
            "monitoring](../../observe/monitoring.md)."
        ),
        sections=(
            Section(
                "Deployment status",
                "The router adds these metrics to its `/metrics` when `narwhal-serve` runs with "
                "`--deployment-status`. They describe the last deployment run of the fleet.",
                "deployment",
            ),
            Section(
                "Restart counts",
                "The router and the attestation sidecar report `narwhal_supervisor_restarts` at "
                "`/metrics` when `NARWHAL_SUPERVISOR_CONTAINER` is set to their container. A "
                "sidecar that runs with `--pod` also reports `narwhal_kubelet_restarts`.",
                "restarts",
            ),
            Section(
                "Witness",
                "`narwhal-witness` serves these metrics at `/metrics`. For its routes, see "
                "[Witness routes](../http-api/witness.md).",
                "witness",
            ),
            Section(
                "Endpoint picker",
                "The endpoint picker serves these metrics at `/metrics` on its `--metrics-port`, "
                "9090 by default. For the picker, see [Gateway API and "
                "Istio](../../integrations/gateway.md).",
                "picker",
            ),
            Section(
                "Tool progress",
                "`narwhal-check` and live `narwhal-profile` serve these metrics at `/metrics` of "
                "the address in `--metrics-url` or `NARWHAL_TOOL_METRICS_URL` while their "
                "operation runs.",
                "tools",
            ),
        ),
    ),
)

ALERTS = AlertPage(
    path="reference/telemetry/alerts.md",
    title="Alert rules",
    description="Every shipped Prometheus alert rule: expression, duration, severity and meaning.",
    intro=(
        "`NarwhalWatchdog` fires all the time by design. Route it to a dead man's switch: when "
        "the receiver stops getting it, Prometheus or its host is down, and no other Narwhal "
        "alert can fire. Check that the watchdog arrives before reading silence from the other "
        "rules as a healthy fleet. Every other rule fires on a fault.\n\nThe monitoring stack and "
        "the Helm chart load the same rules. The table groups them by what failed, and a section "
        "for each rule explains its meaning and its expression. For sending the alerts to an "
        "Alertmanager, see [Prometheus Operator and "
        "DCGM](../../integrations/monitoring.md#send-alerts-to-alertmanager)."
    ),
    after="A rule without a duration fires on the first evaluation that matches.",
    groups=(
        ("Alerting", ("NarwhalWatchdog",)),
        (
            "Engines",
            (
                "NarwhalEngineDown",
                "NarwhalHostDown",
                "NarwhalEngineNodeNotReady",
                "NarwhalEngineEjected",
            ),
        ),
        (
            "Routers",
            (
                "NarwhalRouterDown",
                "NarwhalStandbyRouterDown",
                "NarwhalNoRouterReady",
                "NarwhalMultipleRoutersReady",
            ),
        ),
        (
            "Requests",
            (
                "NarwhalErrorBurst",
                "NarwhalRejectedRising",
                "NarwhalExpiredRising",
                "NarwhalRetryDeniedRising",
                "NarwhalUnservedRising",
            ),
        ),
        ("Pools", ("NarwhalPoolStarved", "NarwhalPrefillBelowFloor", "NarwhalDecodeBelowFloor")),
    ),
)

# Each list or count below gives every metric family of the router at least one sample, so
# that its label names show.
STATE: dict[str, Any] = {
    "serving": {"attempt_failures": [{"phase": "prefill", "reason": "engine_error", "count": 1}]},
    "handoff": {"e0": {"kv_lease_s": 30, "renewal_s": 5, "bound_s": 25.0}},
    "probation": ["e0"],
    "health": {"e0": {"scored": 1, "undersampled": 1, "prefill_paused": True, "prefill_pauses": 1}},
    "ejected": ["e0"],
    "quarantined": ["e0"],
    "holds": {
        "timed": [{"iid": "e0", "held_s": 1.0, "remaining_s": 1.0}],
        "inference": [{"iid": "e0", "held_s": 1.0, "recorded_producers": []}],
    },
    "breaker": {
        "failures": {"e0": {"connection": 1}},
        "verifying": [{"iid": "e0", "kind": "inference"}],
        "ejections": [{"iid": "e0", "cause": "liveness", "count": 1}],
        "hold_starts": [{"iid": "e0", "kind": "timed", "count": 1}],
        "hold_ends": [{"iid": "e0", "kind": "timed", "cause": "expired", "count": 1}],
        "probes": [{"iid": "e0", "kind": "inference", "outcome": "passed", "count": 1}],
        "readmissions": [{"iid": "e0", "evidence": "lifecycle", "count": 1}],
    },
    "control": {
        "decisions": {"reactive:applied": 1},
        "last_decision": {
            "at": 1.0,
            "prefill": 1,
            "decode": 1,
            "by": "reactive",
            "reason": "pressure",
            "result": "applied",
            "applied": True,
            "prefill_work": 1.0,
            "decode_work": 1.0,
            "projected_ttft_ratio": 1.0,
            "projected_tpot_ratio": 1.0,
            "objective": 1.0,
            "objective_delta": 1.0,
            "decode_tokens_per_engine": 1.0,
            "decode_slo_capacity_tokens": 1.0,
            "decode_kv_capacity_tokens": 1.0,
            "decode_requests_per_engine": 1.0,
            "decode_correction": 1.0,
            "decode_profile_covered": True,
        },
    },
    "demand_evidence": {"trend_ratio": 1.0, "risk_events": {"slot_wait": 1}},
    "attainment": {"pruned_buckets": 1, "pruned_outcomes": 1},
}
DEPLOYMENT_STATUS: dict[str, Any] = {
    "run_id": "run",
    "target": "ssh",
    "stages": [{"stage": "images", "instance": "e0", "state": "passed", "reused_from": "run0"}],
    "updated_at": 1.0,
    "last_passed_at": 1.0,
    "qualified_at": 1.0,
    "profiled_at": 1.0,
    "calibrated_at": 1.0,
    "fabric": [{"edge": "e0->e1", "measured_gbps": 1.0, "budget_gbps": 1.0}],
    "engines": [{"iid": "e0", "generation": "sha256:0", "attested_at": 1.0}],
    "engine_nodes": [{"iid": "e0", "node": "node", "ready": True}],
}
ROUTER_MODULES = ("traffic", "control", "engines", "runtime")
# The router renders its latency histograms in render.py; they list with the traffic metrics.
HISTOGRAMS = "traffic"


def families(metrics: Iterable[Metric]) -> list[Family]:
    """Name, type, help text and sample label names of each metric family."""
    found = []
    for metric in metrics:
        labels: list[str] = []
        for sample in metric.samples:
            for label in sample.labels:
                if label not in labels and not (label == "le" and metric.type == "histogram"):
                    labels.append(label)
        name = f"{metric.name}_total" if metric.type == "counter" else metric.name
        found.append(Family(name, metric.type, tuple(labels), metric.documentation))
    return found


def sources() -> dict[str, list[Metric]]:
    """Metric families of every metric source, rendered from the fixture state."""
    from narwhal.gateway import metrics as picker_metrics
    from narwhal.gateway.picker import Picker
    from narwhal.observability.metrics.deployment import render_deployment
    from narwhal.observability.metrics.render import render as render_router
    from narwhal.observability.restarts import render_restarts
    from narwhal.observability.tools import ToolActivity
    from narwhal.runtime.witness import StateFile, Witness

    found: dict[str, list[Metric]] = {}
    with router_app() as app:
        router = app.state.router
        state = _merged(router.state(), STATE)
        requests = {"e0": 1}
        found["router"] = list(render_router(state, router.histograms, requests))
        for name, module in _router_modules().items():
            found[name] = []
            for function in _render_functions(module):
                wanted = inspect.signature(function).parameters
                found[name] += function(requests if "requests" in wanted else state)
    found["deployment"] = list(render_deployment(DEPLOYMENT_STATUS))
    found["restarts"] = list(render_restarts({"router": 0}, {"engine": 0}))
    with tempfile.TemporaryDirectory() as directory:
        state_file = StateFile(Path(directory) / "witness.json")
        state_file.save({"epoch": 1, "holder": "router-a:1", "ttl_s": 5.0, "released": False})
        found["witness"] = list(Witness(state_file, clock=lambda: 0.0).metrics())
    found["picker"] = list(picker_metrics.render(Picker(["router-0"], 8000)))
    activity = ToolActivity("profile")
    activity.use(["e0"])
    activity.plan(1)
    found["tools"] = list(activity.render())
    return found


def section_families(collected: Mapping[str, Iterable[Metric]]) -> dict[str, list[Family]]:
    """Families of each section source, with the router histograms listed as traffic metrics."""
    found = {name: families(metrics) for name, metrics in collected.items()}
    router = found.pop("router")
    owned = {family.name for name in ROUTER_MODULES for family in found[name]}
    order = {family.name: index for index, family in enumerate(router)}
    found[HISTOGRAMS] += [family for family in router if family.name not in owned]
    for name in ROUTER_MODULES:
        found[name] = sorted(found[name], key=lambda family: order[family.name])
    return found


def page_families(
    page: MetricPage, found: Mapping[str, Sequence[Family]]
) -> list[tuple[Section, list[Family]]]:
    """Sections of a metric page, each with the families that it lists."""
    patterns: dict[str, list[re.Pattern[str]]] = {}
    for section in page.sections:
        if section.pattern:
            patterns.setdefault(section.source, []).append(re.compile(section.pattern))
    listed = []
    for section in page.sections:
        claimed = patterns.get(section.source, [])
        if section.pattern:
            wanted = re.compile(section.pattern)
            kept = [f for f in found[section.source] if wanted.fullmatch(f.name)]
        else:
            kept = [
                f
                for f in found[section.source]
                if not any(pattern.fullmatch(f.name) for pattern in claimed)
            ]
        listed.append((section, kept))
    return listed


def render(page: MetricPage, found: Mapping[str, Sequence[Family]]) -> str:
    """Markdown text of a metric page."""
    parts = _front(page.title, page.description, page.intro)
    for section, listed in page_families(page, found):
        parts += [f"## {section.heading}"] if section.heading else []
        parts += [section.text] if section.text else []
        rows = [
            (
                f"`{family.name}`",
                family.type,
                ", ".join(f"`{label}`" for label in family.labels),
                _sentence(family.help),
            )
            for family in listed
        ]
        parts.append(table(HEADER, *rows))
    return "\n\n".join(parts) + "\n"


def alerts(path: Path = ALERT_RULES) -> list[Alert]:
    """Alert rules of a Prometheus rule file, in file order."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [
        Alert(
            name=rule["alert"],
            expr=" ".join(str(rule["expr"]).split()),
            duration=str(rule.get("for", "")),
            severity=str(rule.get("labels", {}).get("severity", "")),
            summary=str(rule.get("annotations", {}).get("summary", "")),
            description=str(rule.get("annotations", {}).get("description", "")),
        )
        for group in document["groups"]
        for rule in group["rules"]
        if "alert" in rule
    ]


def render_alerts(page: AlertPage, rules: Sequence[Alert]) -> str:
    """Markdown text of the alert page."""
    failed = {name: group for group, names in page.groups for name in names}
    order = [group for group, _ in page.groups]
    rows: list[tuple[str, ...]] = [
        (
            failed.get(rule.name, ""),
            f"`{rule.name}`",
            f"`{rule.severity}`",
            rule.duration,
            _sentence(rule.summary),
        )
        for rule in sorted(
            rules, key=lambda rule: order.index(failed[rule.name]) if rule.name in failed else -1
        )
    ]
    header: tuple[str, ...] = ("Area", "Alert", "Severity", "For", "Summary")
    if not page.groups:
        header, rows = header[1:], [row[1:] for row in rows]
    parts = _front(page.title, page.description, page.intro)
    parts += [table(header, *rows), page.after]
    for rule in rules:
        parts.append(f"## `{rule.name}`")
        parts += [_literals(rule.description)] if rule.description else []
        parts.append(f"```promql\n{rule.expr}\n```")
    return "\n\n".join(parts) + "\n"


def main() -> int:
    """Write every page under docs/."""
    argparse.ArgumentParser(description=DESCRIPTION).parse_args()
    found = section_families(sources())
    written = [(page.path, render(page, found)) for page in PAGES]
    written.append((ALERTS.path, render_alerts(ALERTS, alerts())))
    for path, text in written:
        target = DOCS / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        print(f"docs/{path}")
    return 0


def _front(title: str, description: str, intro: str) -> list[str]:
    return [
        f"---\n# Generated by {SCRIPT}. Do not edit.\ndescription: {json.dumps(description)}\n---",
        f"# {title}",
        intro,
    ]


def _router_modules() -> dict[str, ModuleType]:
    from narwhal.observability.metrics import control, engines, runtime, traffic

    return {"traffic": traffic, "control": control, "engines": engines, "runtime": runtime}


def _render_functions(module: ModuleType) -> list[Callable[..., Iterator[Metric]]]:
    return [
        function
        for name, function in vars(module).items()
        if name.startswith("render_")
        and callable(function)
        and getattr(function, "__module__", "") == module.__name__
    ]


def _merged(base: Mapping[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    found = copy.deepcopy(dict(base))
    for key, value in extra.items():
        if isinstance(value, Mapping) and isinstance(found.get(key), Mapping):
            found[key] = _merged(found[key], value)
        else:
            found[key] = copy.deepcopy(value)
    return found


def _sentence(text: str) -> str:
    text = " ".join(text.split())
    if text and text[0].islower() and not LITERAL.match(text):
        text = text[0].upper() + text[1:]
    return _literals(text if not text or text[-1] in ".!?" else text + ".").replace("|", "\\|")


def _literals(text: str) -> str:
    """Text with its literals in backticks, outside the inline code and links it already has."""
    return outside_code(text, lambda plain: LITERAL.sub(lambda match: f"`{match[1]}`", plain))


if __name__ == "__main__":
    raise SystemExit(main())
