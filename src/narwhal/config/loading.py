"""Reader of fleet files that reports every invalid field in one error."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import MISSING, fields
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlsplit

from ..backends import load as load_backend
from ..contracts import FLEET, ContractVersionError, validate_document
from ..scheduling.control import SLO, Thresholds
from ..serving.policy import ServingPolicy
from ..types import Role
from .environment import resolve_endpoint
from .model import (
    CONTRACT_LAYOUT_FLAGS,
    EngineContract,
    EngineSpec,
    FleetConfig,
    HardwareSpec,
    ProfileValidationPolicy,
    SharedDeviceAllocation,
    attested_contract_fields,
    checks_handshake,
)


def _defaults(model: type) -> dict[str, Any]:
    """Default value of each field of a dataclass."""
    return {field.name: field.default for field in fields(model) if field.default is not MISSING}


_SLO = _defaults(SLO)
_THRESHOLDS = _defaults(Thresholds)
_PROFILE_VALIDATION = _defaults(ProfileValidationPolicy)
_CONTRACT = _defaults(EngineContract)
_FLEET = _defaults(FleetConfig)
_ENGINE = _defaults(EngineSpec)


def load(path: str | Path) -> FleetConfig:
    """Configuration read from a fleet file, with every field checked."""
    data = Path(path).read_bytes()
    raw = json.loads(data.decode(), parse_constant=_reject_constant)
    try:
        validate_document(raw, FLEET)
    except ContractVersionError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    problems = _unknown_keys(raw)
    for key in ("model", "engines", "slo"):
        if key not in raw:
            problems.append(f"missing required key {key!r}")
    if problems:
        raise ValueError(f"{path}: " + "; ".join(problems))
    engines = _read_engines(problems, raw["engines"])
    slo = _read_slo(problems, raw["slo"])
    sections = {name: _read_section(problems, raw, name) for name in _SECTION_KEYS}
    for name, known in _SECTION_KEYS.items():
        _check_unknown(problems, name, sections[name], known)
    thresholds = _read_thresholds(problems, sections["controller"])
    for name, (parent, key, known) in _NESTED_SECTIONS.items():
        sections[name] = _read_nested_section(problems, sections[parent], key, name)
        _check_unknown(problems, name, sections[name], known)
    serving = _read_serving(problems, sections["serving"])
    early = _read_fleet_fields(problems, sections, _EARLY_FLEET_FIELDS)
    profile_validation = ProfileValidationPolicy(
        **_read_fields(
            problems,
            "profiles",
            sections["profiles"],
            _PROFILE_VALIDATION_READS,
            _PROFILE_VALIDATION,
        )
    )
    hardware = _read_hardware(problems, raw.get("hardware"))
    engine_contract = _read_contract(problems, raw.get("engine_contract"), sections["engine"])
    calibration_path = _read_str(
        problems,
        "engine.first_token_calibration_path",
        sections["engine"].get("first_token_calibration_path", ""),
    )
    key_path = _read_str(
        problems,
        "engine.attestation_key_path",
        sections["engine"].get("attestation_key_path", ""),
    )
    model = _read_name(problems, "model", raw["model"])
    cfg = FleetConfig(
        model=model,
        engines=engines,
        slo=slo,
        thresholds=thresholds,
        serving=serving,
        first_token_calibration_path=Path(calibration_path) if calibration_path else None,
        attestation_key_path=Path(key_path) if key_path else None,
        engine_contract=engine_contract,
        hardware=hardware,
        profile_validation=profile_validation,
        **early,
        **_read_fleet_fields(problems, sections, _FLEET_FIELDS),
    )
    if problems:
        raise ValueError(f"{path}: " + "; ".join(problems))
    if not engines:
        raise ValueError(f"{path} declares no engines")
    seen = {e.iid for e in engines}
    if len(seen) != len(engines):
        raise ValueError(f"{path} repeats an instance id")
    cfg.validate(str(path))
    cfg.source_sha256 = hashlib.sha256(data).hexdigest()
    return cfg


Reader = Callable[[list[str], str, object], Any]


def _read_path(problems: list[str], name: str, value: object) -> Path:
    return Path(_read_str(problems, name, str(value) if isinstance(value, Path) else value))


def _read_fields(
    problems: list[str],
    section: str,
    raw: Mapping[str, Any],
    reads: Mapping[str, Reader],
    defaults: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        key: read(problems, f"{section}.{key}", raw.get(key, defaults[key]))
        for key, read in reads.items()
    }


def _read_fleet_fields(
    problems: list[str],
    sections: Mapping[str, Mapping[str, Any]],
    reads: tuple[tuple[str, str, Reader], ...],
) -> dict[str, Any]:
    values = {}
    for field, section, read in reads:
        key = field.removeprefix(_FIELD_PREFIX.get(section, ""))
        values[field] = read(
            problems, f"{section}.{key}", sections[section].get(key, _FLEET[field])
        )
    return values


def _read_engines(problems: list[str], raw: object) -> list[EngineSpec]:
    if not isinstance(raw, list):
        problems.append("engines must be a list")
        return []
    engines = []
    for k, e in enumerate(raw):
        spec = _read_engine(problems, f"engines[{k}]", e)
        if spec is not None:
            engines.append(spec)
    return engines


def _read_slo(problems: list[str], raw: object) -> SLO:
    if not isinstance(raw, dict):
        problems.append("slo must be an object")
        return SLO(ttft_s=0.0, tpot_s=0.0)
    _check_unknown(problems, "slo", raw, _SLO_KEYS)
    return SLO(
        ttft_s=_read_float(problems, "slo.ttft_s", raw.get("ttft_s")),
        tpot_s=_read_float(problems, "slo.tpot_s", raw.get("tpot_s")),
        **_read_fields(
            problems, "slo", raw, {"router_overhead_s": _read_float, "origin": _read_str}, _SLO
        ),
    )


def _read_thresholds(problems: list[str], controller: dict) -> Thresholds:
    raw = _read_nested_section(problems, controller, "thresholds", "controller.thresholds")
    _check_unknown(problems, "controller.thresholds", raw, _THRESHOLD_KEYS)
    return Thresholds(
        **_read_fields(problems, "controller.thresholds", raw, _THRESHOLD_READS, _THRESHOLDS)
    )


def _read_serving(problems: list[str], raw: dict) -> ServingPolicy:
    serving_keys = {f.name for f in fields(ServingPolicy)}
    serving = ServingPolicy(**{k: v for k, v in raw.items() if k in serving_keys})
    try:
        serving.validate()
    except ValueError as exc:
        problems.append(str(exc))
    return serving


def _read_hardware(problems: list[str], raw: object) -> HardwareSpec | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        problems.append("hardware must be an object")
        return None
    _check_unknown(problems, "hardware", raw, _HARDWARE_KEYS)
    accelerator = raw.get("accelerator")
    if not isinstance(accelerator, str):
        problems.append("hardware.accelerator must be a string")
        accelerator = ""
    return HardwareSpec(
        accelerator=accelerator,
        accelerators_per_engine=_read_int(
            problems, "hardware.accelerators_per_engine", raw.get("accelerators_per_engine")
        ),
        tensor_parallel=_read_int(problems, "hardware.tensor_parallel", raw.get("tensor_parallel")),
    )


def _read_contract(
    problems: list[str], raw: object, engine_raw: dict[str, Any]
) -> EngineContract | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        problems.append("engine_contract must be an object")
        return None
    _check_unknown(problems, "engine_contract", raw, _ENGINE_CONTRACT_KEYS)
    attested = attested_contract_fields(str(engine_raw.get("backend", _FLEET["backend"])))
    handshake_checked = checks_handshake(attested)
    handshake_raw = raw.get("enforce_handshake_compat", handshake_checked or None)
    handshake = (
        None
        if handshake_raw is None and not handshake_checked
        else _read_bool(problems, "engine_contract.enforce_handshake_compat", handshake_raw)
    )
    for name in CONTRACT_LAYOUT_FLAGS:
        value = raw.get(name)
        if value is not None and not isinstance(value, bool):
            problems.append(f"engine_contract.{name} must be a boolean or null")
    defaults = {**_CONTRACT, "connector": _contract_connector(engine_raw)}
    return EngineContract(
        **_read_fields(problems, "engine_contract", raw, _CONTRACT_READS, defaults),
        cross_layers_blocks=raw.get("cross_layers_blocks"),
        hybrid_kv_cache_manager=raw.get("hybrid_kv_cache_manager"),
        enforce_handshake_compat=handshake,
    )


def _read_endpoint(problems: list[str], field: str, raw: object, schemes: tuple[str, ...]) -> str:
    try:
        value = resolve_endpoint(_read_str(problems, field, raw), field)
    except ValueError as exc:
        problems.append(str(exc))
        return ""
    try:
        parts = urlsplit(value)
        valid = parts.scheme in schemes and bool(parts.hostname) and parts.port != 0
    except ValueError:
        valid = False
    if not valid and isinstance(raw, str):
        starts = " or ".join(f"{scheme}://" for scheme in schemes)
        problems.append(
            f"{field} must be an {starts} URL with a host and a valid port, got {raw!r}"
        )
    return value


def _read_name(problems: list[str], field: str, raw: object) -> str:
    value = _read_str(problems, field, raw)
    if isinstance(raw, str) and not value.strip():
        problems.append(f"{field} must not be empty")
    return value


_KNOWN_KEYS = {
    "schema",
    "schema_version",
    "model",
    "engines",
    "slo",
    "controller",
    "serving",
    "engine",
    "recovery",
    "profiles",
    "engine_contract",
    "hardware",
}

_SLO_KEYS = {"ttft_s", "tpot_s", "router_overhead_s", "origin"}
_ENGINE_SPEC_KEYS = {"iid", "url", "role", "pin", "attestation_url", "shared_device"}
_SHARED_DEVICE_KEYS = {"group", "gpu_uuid", "device_allowance", "gpu_memory_utilization"}


def read_engine_spec(raw: object, label: str = "engine", *, strict: bool = True) -> EngineSpec:
    """Engine record read from one engine entry of a fleet file."""
    problems: list[str] = []
    spec = _read_engine(problems, label, raw, strict=strict)
    if problems or spec is None:
        raise ValueError("; ".join(problems))
    return spec


def _read_engine(
    problems: list[str], label: str, e: object, *, strict: bool = True
) -> EngineSpec | None:
    if not isinstance(e, dict):
        problems.append(f"{label} must be an object")
        return None
    if strict:
        _check_unknown(problems, label, e, _ENGINE_SPEC_KEYS)
    missing = [key for key in ("iid", "url") if key not in e]
    problems.extend(f"{label} is missing {key!r}" for key in missing)
    if missing:
        return None
    pin = e.get("pin", _ENGINE["pin"])
    if not isinstance(pin, bool):
        problems.append(f"{label}.pin must be a boolean")
        return None
    iid = _read_name(problems, f"{label}.iid", e["iid"])
    url = _read_endpoint(problems, f"{label}.url", e["url"], ("http",))
    attestation = e.get("attestation_url", _ENGINE["attestation_url"])
    role_name = _read_str(problems, f"{label}.role", e.get("role", _ENGINE["role"].value))
    try:
        role = Role(role_name)
    except ValueError:
        problems.append(f"{label}.role must be 'prefill' or 'decode', got {role_name!r}")
        role = Role.DECODE
    return EngineSpec(
        iid=iid,
        url=url.rstrip("/"),
        role=role,
        pin=pin,
        attestation_url=(
            _read_endpoint(problems, f"{label}.attestation_url", attestation, ("http", "https"))
            if attestation != ""
            else ""
        ),
        shared_device=_read_shared_device(problems, label, e.get("shared_device")),
    )


def _read_shared_device(
    problems: list[str], label: str, raw: object
) -> SharedDeviceAllocation | None:
    if raw is None:
        return None
    name = f"{label}.shared_device"
    if not isinstance(raw, dict):
        problems.append(f"{name} must be an object")
        return None
    _check_unknown(problems, name, raw, _SHARED_DEVICE_KEYS)
    return SharedDeviceAllocation(
        group=_read_str(problems, f"{name}.group", raw.get("group")),
        gpu_uuid=_read_str(problems, f"{name}.gpu_uuid", raw.get("gpu_uuid")),
        device_allowance=_read_float(
            problems, f"{name}.device_allowance", raw.get("device_allowance")
        ),
        gpu_memory_utilization=_read_float(
            problems, f"{name}.gpu_memory_utilization", raw.get("gpu_memory_utilization")
        ),
    )


_CONTROLLER_KEYS = {
    "monitor_interval_s",
    "monitor_failure_limit",
    "advisory",
    "min_prefill",
    "min_decode",
    "opening_prefill",
    "flip_history",
    "thresholds",
    "reactive",
}
_THRESHOLD_KEYS = {
    "expand",
    "shrink",
    "cooldown_s",
    "sustained_intervals",
    "dwell_s",
    "panic_ratio",
    "flip_resident_guard",
}
_SERVING_KEYS = {
    "admission",
    "admission_margin",
    "max_connections",
    "request_timeout_s",
    "prefill_timeout_s",
    "graceful_timeout_s",
    *(f.name for f in fields(ServingPolicy)),
}
_ENGINE_KEYS = {
    "backend",
    "connector",
    "dialect",
    "tokenize",
    "chars_per_token",
    "tokenize_timeout_s",
    "engine_api_key_env",
    "control_connections",
    "pool_timeout_s",
    "connect_timeout_s",
    "health_timeout_s",
    "decode_read_timeout_s",
    "first_token_timeout_s",
    "first_token_calibration_path",
    "attestation_key_path",
}
_RECOVERY_KEYS = {
    "eject_after",
    "readmit_every",
    "liveness_every",
    "liveness_misses",
    "engine_restart_policy",
    "failure_quarantine_s",
    "state_path",
    "resume",
    "health",
}
_HEALTH_KEYS = {
    "window_s",
    "drift_band",
    "min_samples",
    "probation_windows",
    "evict_windows",
    "recovery_windows",
    "probation_penalty_s",
    "relative_band",
}
_PROFILE_KEYS = {"path", "max_decode_fit_mape", "max_decode_cv_mape"}


_ENGINE_CONTRACT_KEYS = {f.name for f in fields(EngineContract)}


_HARDWARE_KEYS = {"accelerator", "accelerators_per_engine", "tensor_parallel"}


def _contract_connector(engine_raw: dict[str, Any]) -> str:
    """Contract name of the configured connector, or an empty string when it is unknown."""
    try:
        backend = load_backend(str(engine_raw.get("backend", _FLEET["backend"])))
        name = str(engine_raw.get("connector", backend.default_connector))
        return backend.connector(name).contract_name
    except ValueError:
        return ""


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"non-finite JSON constant {name}")


def _read_bool(problems: list[str], name: str, value: object) -> bool:
    if not isinstance(value, bool):
        problems.append(f"{name} must be a boolean")
        return False
    return value


def _read_str(problems: list[str], name: str, value: object) -> str:
    if not isinstance(value, str):
        problems.append(f"{name} must be a string")
        return ""
    return value


def _read_int(problems: list[str], name: str, value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        problems.append(f"{name} must be an integer")
        return 0
    return value


def _read_float(problems: list[str], name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        problems.append(f"{name} must be a number")
        return 0.0
    try:
        converted = float(value)
    except OverflowError:
        converted = math.inf
    if not math.isfinite(converted):
        problems.append(f"{name} must be finite")
        return 0.0
    return converted


def _read_section(problems: list[str], raw: dict, name: str) -> dict:
    value = raw.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        problems.append(f"{name} must be an object")
        return {}
    return value


def _read_nested_section(problems: list[str], raw: dict, key: str, name: str) -> dict:
    value = raw.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        problems.append(f"{name} must be an object")
        return {}
    return value


def _check_unknown(problems: list[str], name: str, raw: dict, known: set[str]) -> None:
    unknown = sorted(key for key in raw if key not in known and not key.startswith("_"))
    problems.extend(
        f"unknown {name} key {key!r} (a typo falls back to the default silently)" for key in unknown
    )


def _unknown_keys(raw: dict) -> list[str]:
    unknown = sorted(k for k in raw if k not in _KNOWN_KEYS and not k.startswith("_"))
    return [f"unknown key {k!r} (a typo falls back to the default silently)" for k in unknown]


_REACTIVE_KEYS = {
    f.name.removeprefix("reactive_") for f in fields(FleetConfig) if f.name.startswith("reactive_")
}
_SECTION_KEYS = {
    "controller": _CONTROLLER_KEYS,
    "serving": _SERVING_KEYS,
    "engine": _ENGINE_KEYS,
    "recovery": _RECOVERY_KEYS,
    "profiles": _PROFILE_KEYS,
}
_NESTED_SECTIONS = {
    "controller.reactive": ("controller", "reactive", _REACTIVE_KEYS),
    "recovery.health": ("recovery", "health", _HEALTH_KEYS),
}
_FIELD_PREFIX = {
    "controller.reactive": "reactive_",
    "recovery.health": "health_",
    "profiles": "profiles_",
}
_SLO_READS: dict[str, Reader] = {"router_overhead_s": _read_float, "origin": _read_str}
_THRESHOLD_READS: dict[str, Reader] = {
    "expand": _read_float,
    "shrink": _read_float,
    "cooldown_s": _read_float,
    "sustained_intervals": _read_int,
    "dwell_s": _read_float,
    "panic_ratio": _read_float,
    "flip_resident_guard": _read_int,
}
_PROFILE_VALIDATION_READS: dict[str, Reader] = {
    "max_decode_fit_mape": _read_float,
    "max_decode_cv_mape": _read_float,
}
_CONTRACT_READS: dict[str, Reader] = {
    "engine_version": _read_str,
    "image_digest": _read_str,
    "transfer_version": _read_str,
    "connector_version": _read_int,
    "model_architecture": _read_str,
    "model_dtype": _read_str,
    "kv_heads": _read_int,
    "head_size": _read_int,
    "hidden_layers": _read_int,
    "attention_backend": _read_str,
    "kv_cache_dtype": _read_str,
    "connector": _read_str,
    "kv_role": _read_str,
    "transfer_mode": _read_str,
    "speculative_config": _read_str,
}
_EARLY_FLEET_FIELDS: tuple[tuple[str, str, Reader], ...] = (
    ("advisory", "controller", _read_bool),
    ("min_prefill", "controller", _read_int),
    ("min_decode", "controller", _read_int),
)
_FLEET_FIELDS: tuple[tuple[str, str, Reader], ...] = (
    ("monitor_interval_s", "controller", _read_float),
    ("monitor_failure_limit", "controller", _read_int),
    ("opening_prefill", "controller", _read_int),
    ("admission", "serving", _read_str),
    ("admission_margin", "serving", _read_float),
    ("reactive_window_s", "controller.reactive", _read_float),
    ("reactive_evidence_span_s", "controller.reactive", _read_float),
    ("reactive_evidence_max_span_s", "controller.reactive", _read_float),
    ("reactive_evidence_min_arrivals", "controller.reactive", _read_int),
    ("reactive_demand_rise_tolerance", "controller.reactive", _read_float),
    ("reactive_confirmations", "controller.reactive", _read_int),
    ("reactive_utilization", "controller.reactive", _read_float),
    ("reactive_min_arrivals", "controller.reactive", _read_int),
    ("reactive_demand_floor", "controller.reactive", _read_float),
    ("reactive_movement_margin", "controller.reactive", _read_float),
    ("reactive_step_s", "controller.reactive", _read_float),
    ("reactive_decode_correction_min", "controller.reactive", _read_float),
    ("reactive_decode_correction_max", "controller.reactive", _read_float),
    ("reactive_decode_correction_alpha", "controller.reactive", _read_float),
    ("reactive_decode_correction_min_samples", "controller.reactive", _read_int),
    ("reactive_prefill_correction_min", "controller.reactive", _read_float),
    ("reactive_prefill_correction_max", "controller.reactive", _read_float),
    ("reactive_prefill_correction_alpha", "controller.reactive", _read_float),
    ("reactive_prefill_correction_min_samples", "controller.reactive", _read_int),
    ("reactive_decode_recovery", "controller.reactive", _read_bool),
    ("health_window_s", "recovery.health", _read_float),
    ("health_drift_band", "recovery.health", _read_float),
    ("health_min_samples", "recovery.health", _read_int),
    ("health_probation_windows", "recovery.health", _read_int),
    ("health_evict_windows", "recovery.health", _read_int),
    ("health_recovery_windows", "recovery.health", _read_int),
    ("health_probation_penalty_s", "recovery.health", _read_float),
    ("health_relative_band", "recovery.health", _read_float),
    ("eject_after", "recovery", _read_int),
    ("readmit_every", "recovery", _read_int),
    ("liveness_every", "recovery", _read_int),
    ("liveness_misses", "recovery", _read_int),
    ("engine_restart_policy", "recovery", _read_str),
    ("tokenize_timeout_s", "engine", _read_float),
    ("max_connections", "serving", _read_int),
    ("control_connections", "engine", _read_int),
    ("pool_timeout_s", "engine", _read_float),
    ("connect_timeout_s", "engine", _read_float),
    ("health_timeout_s", "engine", _read_float),
    ("flip_history", "controller", _read_int),
    ("graceful_timeout_s", "serving", _read_float),
    ("profiles_path", "profiles", _read_path),
    ("request_timeout_s", "serving", _read_float),
    ("prefill_timeout_s", "serving", _read_float),
    ("chars_per_token", "engine", _read_float),
    ("tokenize", "engine", _read_bool),
    ("engine_api_key_env", "engine", _read_str),
    ("failure_quarantine_s", "recovery", _read_float),
    ("decode_read_timeout_s", "engine", _read_float),
    ("first_token_timeout_s", "engine", _read_float),
    ("state_path", "recovery", _read_path),
    ("resume", "recovery", _read_bool),
    ("backend", "engine", _read_str),
    ("connector", "engine", _read_str),
    ("dialect", "engine", _read_str),
)


def section_keys() -> dict[str, frozenset[str]]:
    """Keys that a fleet file may hold, by section path, with "" for the top level."""
    return {
        "": frozenset(_KNOWN_KEYS),
        "engines[]": frozenset(_ENGINE_SPEC_KEYS),
        "engines[].shared_device": frozenset(_SHARED_DEVICE_KEYS),
        "slo": frozenset(_SLO_KEYS),
        **{name: frozenset(keys) for name, keys in _SECTION_KEYS.items()},
        "controller.thresholds": frozenset(_THRESHOLD_KEYS),
        **{name: frozenset(keys) for name, (_, _, keys) in _NESTED_SECTIONS.items()},
        "engine_contract": frozenset(_ENGINE_CONTRACT_KEYS),
        "hardware": frozenset(_HARDWARE_KEYS),
    }
