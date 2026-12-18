"""Router settings of a fleet: their schema, environment variable and checks."""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .fleet_resource.identity import MAX_ENGINES
from .fleet_resource.patterns import DNS_SUBDOMAIN
from .fleet_resource.rules import array_field, string_field

ENV = "NARWHAL_FLEET_SETTINGS"
PROFILE_ENV = "NARWHAL_PROFILE_LIMITS"
PREFILL_ON_DECODE_ENV = "NARWHAL_PROFILE_PREFILL_ON_DECODE"
MEDIA_ENV = "NARWHAL_MEDIA_DOMAINS"
MAX_MEDIA_DOMAINS = 64
SECTIONS = ("controller", "serving", "recovery", "profiles")
_DECIMAL = r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,6})?$"


@dataclass(frozen=True)
class Setting:
    """One router setting with its type, default and description."""

    path: tuple[str, ...]
    kind: str
    default: Any
    description: str
    choices: tuple[str, ...] = ()
    minimum: int = 0

    @property
    def field(self) -> str:
        """Camel-case path of the setting in the fleet spec."""
        return ".".join(camel(part) for part in self.path)


def camel(name: str) -> str:
    """Camel-case form of a snake-case name."""
    head, *rest = name.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


def _s(
    path: str, kind: str, default: Any, description: str, *choices: str, minimum: int = 0
) -> Setting:
    """Setting declared by its dotted path."""
    return Setting(tuple(path.split(".")), kind, default, description, choices, minimum)


SETTINGS: tuple[Setting, ...] = (
    _s("controller.advisory", "bool", False, "Advise role changes without applying them"),
    _s("controller.min_prefill", "int", 1, "Minimum number of prefill engines"),
    _s("controller.min_decode", "int", 1, "Minimum number of decode engines"),
    _s(
        "controller.opening_prefill",
        "int",
        0,
        "Number of prefill engines in the opening split, or 0 to derive it from the profiles",
    ),
    _s("controller.monitor_interval_s", "decimal", "1.0", "Seconds between controller ticks"),
    _s(
        "controller.monitor_failure_limit",
        "int",
        5,
        "Consecutive failed ticks before the controller reports itself unhealthy",
    ),
    _s("controller.flip_history", "int", 1000, "Maximum number of role changes kept in history"),
    _s(
        "controller.thresholds.expand",
        "decimal",
        "1.0",
        "Pressure threshold for expanding a role pool",
    ),
    _s(
        "controller.thresholds.shrink",
        "decimal",
        "0.5",
        "Pressure threshold for shrinking a role pool",
    ),
    _s(
        "controller.thresholds.cooldown_s",
        "decimal",
        "10.0",
        "Seconds after the router starts and after each move to decode during which a reactive "
        "move to decode is blocked",
    ),
    _s(
        "controller.thresholds.sustained_intervals",
        "int",
        3,
        "Minimum number of consecutive evaluations that a regular role change needs, and of "
        "consecutive controller calls that a panic must last",
    ),
    _s(
        "controller.thresholds.dwell_s",
        "decimal",
        "0.0",
        "Seconds an engine keeps its role after a change or a join; a move that restores "
        "min_prefill skips it",
    ),
    _s(
        "controller.thresholds.panic_ratio",
        "decimal",
        "0.0",
        "Multiple of expand that decode load must reach, with prefill load at most shrink, for a "
        "move to decode to skip the cooldown",
    ),
    _s(
        "controller.thresholds.flip_resident_guard",
        "int",
        0,
        "Resident requests above which an engine keeps its role",
    ),
    _s("controller.reactive.window_s", "decimal", "120.0", "Seconds of demand evidence kept"),
    _s(
        "controller.reactive.evidence_span_s",
        "decimal",
        "60.0",
        "Seconds of evidence a decision needs",
    ),
    _s(
        "controller.reactive.evidence_max_span_s",
        "decimal",
        "120.0",
        "Seconds of evidence a decision reads at most",
    ),
    _s(
        "controller.reactive.evidence_min_arrivals",
        "int",
        10,
        "Arrivals the evidence needs",
    ),
    _s(
        "controller.reactive.demand_rise_tolerance",
        "decimal",
        "0.25",
        "Rise in demand a decision tolerates",
    ),
    _s("controller.reactive.confirmations", "int", 2, "Consecutive decisions before acting"),
    _s("controller.reactive.utilization", "decimal", "0.8", "Target utilization of each role"),
    _s("controller.reactive.min_arrivals", "int", 10, "Arrivals a window needs"),
    _s(
        "controller.reactive.demand_floor",
        "decimal",
        "0.5",
        "Requests a second below which to wait",
    ),
    _s(
        "controller.reactive.movement_margin",
        "decimal",
        "0.05",
        "Gain a role change must bring",
    ),
    _s("controller.reactive.step_s", "decimal", "5.0", "Seconds between reactive decisions"),
    _s(
        "controller.reactive.decode_correction_min",
        "decimal",
        "0.5",
        "Lowest decode profile correction",
    ),
    _s(
        "controller.reactive.decode_correction_max",
        "decimal",
        "2.0",
        "Highest decode profile correction",
    ),
    _s(
        "controller.reactive.decode_correction_alpha",
        "decimal",
        "0.2",
        "Smoothing of the decode profile correction",
    ),
    _s(
        "controller.reactive.decode_correction_min_samples",
        "int",
        8,
        "Samples before the decode correction applies",
    ),
    _s(
        "controller.reactive.prefill_correction_min",
        "decimal",
        "1.0",
        "Lowest prefill profile correction",
    ),
    _s(
        "controller.reactive.prefill_correction_max",
        "decimal",
        "2.0",
        "Highest prefill profile correction",
    ),
    _s(
        "controller.reactive.prefill_correction_alpha",
        "decimal",
        "0.2",
        "Smoothing of the prefill profile correction",
    ),
    _s(
        "controller.reactive.prefill_correction_min_samples",
        "int",
        8,
        "Prefill legs that each prefill correction update needs",
    ),
    _s(
        "controller.reactive.decode_recovery",
        "bool",
        False,
        "Move engines back to decode when decode recovers",
    ),
    _s(
        "serving.admission",
        "enum",
        "predictive",
        "predictive refuses a request that fails the projected TTFT or decode checks; open "
        "skips those predictive refusals, while in-flight and queue limits still apply",
        "predictive",
        "open",
    ),
    _s(
        "serving.admission_margin",
        "decimal",
        "0.0",
        "Fraction of the TTFT target added to the admission budget",
    ),
    _s("serving.max_connections", "int", 768, "Requests in flight at once, the in-flight limit"),
    _s("serving.queue_capacity", "int", 0, "Requests that wait for a seat; 0 returns 429 at once"),
    _s(
        "serving.queue_timeout_s",
        "decimal",
        "0.0",
        "Seconds a request may wait in total in the admission queue and for a prefill seat; "
        "positive with a queue",
    ),
    _s(
        "serving.max_attempts", "int", 2, "Complete prefill and decode attempts per request, 1 to 3"
    ),
    _s("serving.retry_base_s", "decimal", "0.1", "Seconds before the first retry"),
    _s("serving.retry_cap_s", "decimal", "1.0", "Longest delay before a retry"),
    _s("serving.retry_budget", "int", 10, "Retry credits in the pool"),
    _s(
        "serving.retry_replenish",
        "decimal",
        "0.1",
        "Credits each request adds when its output starts streaming or it completes, at most 1",
    ),
    _s("serving.max_request_bytes", "int", 4 * 1024 * 1024, "Largest request body"),
    _s("serving.max_response_bytes", "int", 16 * 1024 * 1024, "Largest response body retained"),
    _s(
        "serving.max_journal_bytes",
        "int",
        256 * 1024 * 1024,
        "Maximum combined size of the request journal and its rotated file",
        minimum=1024 * 1024,
    ),
    _s(
        "serving.prefill_on_decode",
        "bool",
        False,
        "Let a prefill leg run on a decode engine inside its profiled envelope",
    ),
    _s(
        "serving.media_domains",
        "hosts",
        (),
        "Hosts that engines may download images, video and audio from",
    ),
    _s(
        "serving.media_min_pixels",
        "int",
        0,
        "Minimum pixel count output by the model's image processor, used by the router to "
        "estimate image tokens",
    ),
    _s(
        "serving.media_max_pixels",
        "int",
        0,
        "Maximum pixel count output by the model's image processor, used by the router to "
        "estimate image tokens; 0 disables the upper bound",
    ),
    _s("serving.request_timeout_s", "decimal", "600.0", "Seconds a request may take"),
    _s("serving.prefill_timeout_s", "decimal", "120.0", "Seconds a prefill leg may take"),
    _s(
        "serving.graceful_timeout_s",
        "decimal",
        "30.0",
        "Seconds a stopping router lets requests finish",
    ),
    _s(
        "recovery.eject_after",
        "int",
        3,
        "Consecutive failed request legs of one failure class that trigger its action: "
        "ejection, or a health or inference verification",
    ),
    _s("recovery.readmit_every", "int", 10, "Ticks between readmission checks"),
    _s(
        "recovery.liveness_every",
        "int",
        10,
        "Monitor intervals between liveness checks. 0 stops the health probes that eject an "
        "engine, and a fleet with an engine contract still checks process identities every 10 "
        "monitor intervals",
    ),
    _s(
        "recovery.liveness_misses",
        "int",
        2,
        "Consecutive missed liveness checks that eject an engine",
    ),
    _s(
        "recovery.engine_restart_policy",
        "enum",
        "individual",
        "Restart engines one at a time, or as a whole wave",
        "individual",
        "whole_wave",
    ),
    _s(
        "recovery.failure_quarantine_s",
        "decimal",
        "0.0",
        "Seconds an engine that failed a request leg stays out of placement; 0 turns it off",
    ),
    _s("recovery.resume", "bool", False, "Resume from the router's saved state on start"),
    _s("recovery.health.window_s", "decimal", "30.0", "Seconds of latency evidence per window"),
    _s("recovery.health.drift_band", "decimal", "2.0", "Latency ratio to the profile that drifts"),
    _s("recovery.health.min_samples", "int", 3, "Samples a window needs"),
    _s("recovery.health.probation_windows", "int", 3, "Drifting windows before probation"),
    _s("recovery.health.evict_windows", "int", 5, "Drifting windows before eviction"),
    _s("recovery.health.recovery_windows", "int", 3, "Healthy windows before recovery"),
    _s(
        "recovery.health.probation_penalty_s",
        "decimal",
        "1.5",
        "Seconds added to the price of an engine on probation",
    ),
    _s(
        "recovery.health.relative_band",
        "decimal",
        "1.5",
        "Latency ratio to the other engines that drifts",
    ),
    _s(
        "profiles.max_decode_fit_mape",
        "decimal",
        "0.05",
        "Maximum decode-fit mean absolute percentage error (MAPE), expressed as a fraction",
    ),
    _s(
        "profiles.max_decode_cv_mape",
        "decimal",
        "0.13",
        "Maximum cross-validated decode-fit MAPE, expressed as a fraction",
    ),
)


def _leaf(setting: Setting, max_length: int = 16) -> dict[str, Any]:
    """Schema of one setting."""
    description = f"{setting.description}. Default {json.dumps(setting.default)}"
    if setting.kind == "bool":
        return {"type": "boolean", "description": description}
    if setting.kind == "int":
        return {
            "type": "integer",
            "description": description,
            "minimum": setting.minimum,
            "maximum": 2**31 - 1,
        }
    if setting.kind == "hosts":
        host = string_field("A lowercase host name", 253, pattern=DNS_SUBDOMAIN)
        return array_field(description, host, MAX_MEDIA_DOMAINS)
    if setting.kind == "enum":
        return {
            "type": "string",
            "description": description,
            "maxLength": 32,
            "enum": list(setting.choices),
        }
    return {
        "type": "string",
        "description": description,
        "maxLength": max_length,
        "pattern": _DECIMAL,
    }


def schema(section: str, description: str) -> dict[str, Any]:
    """Schema of one settings section of the fleet spec."""
    root: dict[str, Any] = {"type": "object", "description": description, "properties": {}}
    for setting in SETTINGS:
        if setting.path[0] != section:
            continue
        node = root
        for part in setting.path[1:-1]:
            node = node["properties"].setdefault(
                camel(part),
                {"type": "object", "description": f"The {part} settings", "properties": {}},
            )
        node["properties"][camel(setting.path[-1])] = _leaf(setting)
    return root


def _value(setting: Setting, value: Any) -> Any:
    if setting.kind == "decimal":
        return float(value)
    return value


def sections(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Settings set in a fleet spec, keyed as in the fleet configuration."""
    found: dict[str, Any] = {}
    for setting in SETTINGS:
        node: Any = spec
        for part in setting.path:
            node = node.get(camel(part)) if isinstance(node, Mapping) else None
        if node is None:
            continue
        target = found
        for part in setting.path[:-1]:
            target = target.setdefault(part, {})
        target[setting.path[-1]] = _value(setting, node)
    return found


def env(spec: Mapping[str, Any]) -> dict[str, str]:
    """Environment variables that carry the settings of a fleet spec, when any are set.

    The fit limits travel apart from the router settings, and `serving.prefill_on_decode` also has
    its own variable, because only these settings rerun `profile`. The media domains also have
    their own variable, because they rerun `discover`.
    """
    found = sections(spec)
    limits = found.pop("profiles", None)
    variables = {}
    if found:
        variables[ENV] = json.dumps(found, sort_keys=True, separators=(",", ":"))
    if limits:
        variables[PROFILE_ENV] = json.dumps(limits, sort_keys=True, separators=(",", ":"))
    if found.get("serving", {}).get("prefill_on_decode") is True:
        variables[PREFILL_ON_DECODE_ENV] = "true"
    if domains := found.get("serving", {}).get("media_domains"):
        variables[MEDIA_ENV] = json.dumps(domains)
    return variables


def merge(fleet: dict[str, Any], settings: Mapping[str, Any]) -> None:
    """Merge settings into a fleet configuration."""

    def into(target: dict[str, Any], source: Mapping[str, Any]) -> None:
        for key, value in source.items():
            if isinstance(value, Mapping):
                into(target.setdefault(key, {}), value)
            else:
                target[key] = value

    into(fleet, settings)


def read(env: Mapping[str, str]) -> dict[str, Any]:
    """Settings carried by the stage environment."""
    text = env.get(ENV)
    found = json.loads(text) if text else {}
    if not isinstance(found, dict) or set(found) - set(SECTIONS):
        raise ValueError(f"{ENV} must hold the sections {', '.join(SECTIONS)}")
    if limits := env.get(PROFILE_ENV):
        found["profiles"] = json.loads(limits)
        if not isinstance(found["profiles"], dict):
            raise ValueError(f"{PROFILE_ENV} must hold an object")
    return found


def _option(args: Sequence[str], name: str) -> str | None:
    """Last value of an option in the router arguments."""
    found = None
    for index, argument in enumerate(args):
        if argument == name and index + 1 < len(args):
            found = args[index + 1]
        elif argument.startswith(name + "="):
            found = argument.split("=", 1)[1]
    return found


def drain_seconds(fleet: Mapping[str, Any], args: Sequence[str] = ()) -> float:
    """Seconds a router takes to drain: its graceful timeout plus its shutdown drain."""
    from ...config.model import FleetConfig

    serving = fleet.get("serving")
    configured = serving.get("graceful_timeout_s") if isinstance(serving, Mapping) else None
    values = {
        "--graceful-timeout": _option(args, "--graceful-timeout"),
        "--shutdown-drain": _option(args, "--shutdown-drain"),
    }
    try:
        graceful = float(
            values["--graceful-timeout"]
            or (configured if configured is not None else FleetConfig.graceful_timeout_s)
        )
        drain = float(values["--shutdown-drain"] or 0)
    except (TypeError, ValueError) as error:
        raise ValueError(f"the router's graceful timeout or shutdown drain: {error}") from None
    return graceful + drain


def lease_safety_margin(args: Sequence[str] = ()) -> float:
    """Lease safety margin of a router, from its arguments or the default."""
    from ...runtime.lease import DEFAULT_SAFETY_MARGIN_S

    value = _option(args, "--lease-safety-margin")
    try:
        return DEFAULT_SAFETY_MARGIN_S if value is None else float(value)
    except ValueError:
        raise ValueError(f"the router's --lease-safety-margin {value!r} is no number") from None


_CONTRACT_SUPPLIED = "recovery.engine_restart_policy whole_wave requires a complete engine_contract"


def _engine_count(env: Mapping[str, str], controller: Mapping[str, Any]) -> int:
    named = re.compile(r"NARWHAL_NODE_[1-9][0-9]*_(SSH|KUBERNETES_NODE)")
    if count := sum(1 for name in env if named.fullmatch(name)):
        return count
    floors = [controller.get(name, 1) for name in ("min_prefill", "min_decode")]
    return min(MAX_ENGINES, max(2, sum(floor for floor in floors if isinstance(floor, int))))


def problems(env: Mapping[str, str], engines: int | None = None) -> list[str]:
    """Problems of the settings in the environment, in the terms of the fleet spec."""
    try:
        found = read(env)
    except ValueError as error:
        return [str(error)]
    if not found:
        return []
    from ...config import FleetConfig

    fleet = {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": "check",
        "engines": [
            {"iid": f"n{n}", "url": f"http://n{n}:8000", "role": "decode" if n else "prefill"}
            for n in range(engines or _engine_count(env, found.get("controller") or {}))
        ],
        "slo": {"ttft_s": 1.0, "tpot_s": 0.1},
    }
    if backend := env.get("NARWHAL_ENGINE_BACKEND"):
        fleet["engine"] = {"backend": backend}
    merge(fleet, found)
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "fleet.json"
        path.write_text(json.dumps(fleet))
        try:
            FleetConfig.load(path)
        except (TypeError, ValueError) as error:
            text = str(error).removeprefix(f"{path}: ")
            field = re.compile(rf"\b(?:{'|'.join(SECTIONS)})\.[a-z_.]*[a-z_]")
            return [
                field.sub(lambda m: "spec." + ".".join(map(camel, m[0].split("."))), p)
                for p in text.split("; ")
                if p.split(".")[0].split(" ")[0] in SECTIONS and p != _CONTRACT_SUPPLIED
            ]
    return []
