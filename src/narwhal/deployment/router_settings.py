"""The router settings of a `NarwhalFleet`: three sections of the fleet file.

`spec.controller`, `spec.serving` and `spec.recovery` hold them. `SETTINGS` lists each field
once: its fleet-file key, its kind and the router's default, which `narwhal.config` applies
when the field is unset. The schema gives no field a schema default. A fleet that sets none
writes none into its fleet file, so its inputs stay the same. `fleet-limits` merges the
sections a fleet sets into the routers' fleet file. A change to them reruns the stages that an
SLO change reruns.
"""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# The fleet-file sections, as canonical JSON of the sections the fleet sets.
ENV = "NARWHAL_FLEET_SETTINGS"
SECTIONS = ("controller", "serving", "recovery")
_DECIMAL = r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,6})?$"


@dataclass(frozen=True)
class Setting:
    """One field of the router settings.

    It holds its path in the fleet file, the kind of its value, the router's default and what
    it does.
    """

    path: tuple[str, ...]
    kind: str
    default: Any
    description: str
    choices: tuple[str, ...] = ()

    @property
    def field(self) -> str:
        """The field's path under spec, in the spec's camelCase."""
        return ".".join(camel(part) for part in self.path)


def camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


def _s(path: str, kind: str, default: Any, description: str, *choices: str) -> Setting:
    return Setting(tuple(path.split(".")), kind, default, description, choices)


SETTINGS: tuple[Setting, ...] = (
    _s("controller.advisory", "bool", False, "Advise role changes without applying them"),
    _s("controller.min_prefill", "int", 1, "Engines the prefill role keeps at least"),
    _s("controller.min_decode", "int", 1, "Engines the decode role keeps at least"),
    _s("controller.monitor_interval_s", "decimal", "1.0", "Seconds between controller ticks"),
    _s(
        "controller.monitor_failure_limit",
        "int",
        5,
        "Failed ticks in a row before the controller reports itself unhealthy",
    ),
    _s("controller.flip_history", "int", 1000, "Role changes the controller keeps in history"),
    _s("controller.thresholds.expand", "decimal", "1.0", "Pressure that grows a role"),
    _s("controller.thresholds.shrink", "decimal", "0.5", "Pressure that shrinks a role"),
    _s("controller.thresholds.cooldown_s", "decimal", "10.0", "Seconds between role changes"),
    _s(
        "controller.thresholds.sustained_intervals",
        "int",
        3,
        "Ticks a pressure must last before a role changes",
    ),
    _s("controller.thresholds.dwell_s", "decimal", "0.0", "Seconds an engine stays in a role"),
    _s("controller.thresholds.panic_ratio", "decimal", "0.0", "Pressure that skips the cooldown"),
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
    _s("controller.reactive.confirmations", "int", 2, "Decisions in a row before acting"),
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
        "controller.reactive.decode_recovery",
        "bool",
        False,
        "Move engines back to decode when decode recovers",
    ),
    _s(
        "serving.admission",
        "enum",
        "predictive",
        "predictive refuses a request that would miss the TTFT target; open admits every one",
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
    _s("serving.queue_capacity", "int", 0, "Requests that wait for a seat; 0 answers 429 at once"),
    _s(
        "serving.queue_timeout_s",
        "decimal",
        "0.0",
        "Seconds a queued request waits for prefill; positive with a queue",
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
        "Credits each successful original request adds, at most 1",
    ),
    _s("serving.max_request_bytes", "int", 4 * 1024 * 1024, "Largest request body"),
    _s("serving.max_response_bytes", "int", 16 * 1024 * 1024, "Largest response body retained"),
    _s(
        "serving.prefill_on_decode",
        "bool",
        False,
        "Let a prefill leg run on a decode engine inside its profiled envelope",
    ),
    _s("serving.request_timeout_s", "decimal", "600.0", "Seconds a request may take"),
    _s("serving.prefill_timeout_s", "decimal", "120.0", "Seconds a prefill leg may take"),
    _s(
        "serving.graceful_timeout_s",
        "decimal",
        "30.0",
        "Seconds a stopping router lets requests finish",
    ),
    _s("recovery.eject_after", "int", 3, "Failed checks before an engine leaves placement"),
    _s("recovery.readmit_every", "int", 10, "Ticks between readmission checks"),
    _s(
        "recovery.liveness_every",
        "int",
        10,
        "Monitor intervals between liveness checks. 0 stops the health probes that eject an "
        "engine, and a fleet with an engine contract still checks process identities every 10 "
        "monitor intervals",
    ),
    _s("recovery.liveness_misses", "int", 2, "Missed liveness checks before an engine leaves"),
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
)


def _leaf(setting: Setting, max_length: int = 16) -> dict[str, Any]:
    description = f"{setting.description}. Default {json.dumps(setting.default)}"
    if setting.kind == "bool":
        return {"type": "boolean", "description": description}
    if setting.kind == "int":
        return {
            "type": "integer",
            "description": description,
            "minimum": 0,
            "maximum": 2**31 - 1,
        }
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
    """Return the schema of one section, from `SETTINGS`."""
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
    """Return the fleet-file sections a fleet's spec sets, with fleet-file keys and values."""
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
    """Return the variable that carries the sections, when the spec sets any."""
    found = sections(spec)
    if not found:
        return {}
    return {ENV: json.dumps(found, sort_keys=True, separators=(",", ":"))}


def merge(fleet: dict[str, Any], settings: Mapping[str, Any]) -> None:
    """Write `settings`, sections as `sections()` gives them, over the fleet file's own."""

    def into(target: dict[str, Any], source: Mapping[str, Any]) -> None:
        for key, value in source.items():
            if isinstance(value, Mapping):
                into(target.setdefault(key, {}), value)
            else:
                target[key] = value

    into(fleet, settings)


def read(env: Mapping[str, str]) -> dict[str, Any]:
    """Return the sections the variable carries, or none."""
    text = env.get(ENV)
    if not text:
        return {}
    found = json.loads(text)
    if not isinstance(found, dict) or set(found) - set(SECTIONS):
        raise ValueError(f"{ENV} must hold the sections {', '.join(SECTIONS)}")
    return found


def _option(args: Sequence[str], name: str) -> str | None:
    """Return the last value `args` give the narwhal-serve option `name`, as argparse takes it."""
    found = None
    for index, argument in enumerate(args):
        if argument == name and index + 1 < len(args):
            found = args[index + 1]
        elif argument.startswith(name + "="):
            found = argument.split("=", 1)[1]
    return found


def drain_seconds(fleet: Mapping[str, Any], args: Sequence[str] = ()) -> float:
    """Return the seconds a stopping router may spend on its requests in flight.

    That is its `--shutdown-drain` when `args` set it, else its graceful timeout:
    `--graceful-timeout` in `args`, or the fleet file's `serving.graceful_timeout_s`, which
    defaults as `narwhal.config` does. `fleet` is the routers' fleet file and `args` the
    narwhal-serve options a fleet adds. A supervisor gives the router this long, and its stop
    grace on top, before SIGKILL.
    """
    from ..config.model import FleetConfig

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
    """Return the seconds a router fences before its lease expires.

    That is its `--lease-safety-margin` when the narwhal-serve options `args` set it, else the
    router's default.
    """
    from ..runtime.lease import DEFAULT_SAFETY_MARGIN_S

    value = _option(args, "--lease-safety-margin")
    try:
        return DEFAULT_SAFETY_MARGIN_S if value is None else float(value)
    except ValueError:
        raise ValueError(f"the router's --lease-safety-margin {value!r} is no number") from None


# The check fleet has no engine_contract. A run writes the attested one before a router reads
# the fleet file.
_CONTRACT_SUPPLIED = "recovery.engine_restart_policy whole_wave requires a complete engine_contract"


def problems(env: Mapping[str, str]) -> list[str]:
    """Return what the router's own fleet-file check refuses in the sections, by spec field."""
    try:
        found = read(env)
    except ValueError as error:
        return [str(error)]
    if not found:
        return []
    from ..config import FleetConfig

    fleet = {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": "check",
        "engines": [
            {"iid": f"n{n}", "url": f"http://127.0.0.1:{n}", "role": role}
            for n, role in ((1, "prefill"), (2, "decode"))
        ],
        "slo": {"ttft_s": 1.0, "tpot_s": 0.1},
    }
    merge(fleet, found)
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "fleet.json"
        path.write_text(json.dumps(fleet))
        try:
            FleetConfig.load(path)
        except (TypeError, ValueError) as error:
            text = str(error).removeprefix(f"{path}: ")
            # Every field the router names, in the fleet file's spelling.
            field = re.compile(rf"\b(?:{'|'.join(SECTIONS)})\.[a-z_.]*[a-z_]")
            return [
                field.sub(lambda m: "spec." + ".".join(map(camel, m[0].split("."))), p)
                for p in text.split("; ")
                if p.split(".")[0].split(" ")[0] in SECTIONS and p != _CONTRACT_SUPPLIED
            ]
    return []
