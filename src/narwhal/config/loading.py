from __future__ import annotations

import hashlib
import json
import math
from dataclasses import MISSING, fields
from pathlib import Path
from typing import Any, NoReturn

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
    """Return the default of each field of the dataclass `model` that has a plain default."""
    return {field.name: field.default for field in fields(model) if field.default is not MISSING}


_SLO = _defaults(SLO)
_THRESHOLDS = _defaults(Thresholds)
_PROFILE_VALIDATION = _defaults(ProfileValidationPolicy)
_CONTRACT = _defaults(EngineContract)
_FLEET = _defaults(FleetConfig)
_ENGINE = _defaults(EngineSpec)


def load(path: str | Path) -> FleetConfig:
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
    engines = []
    if not isinstance(raw["engines"], list):
        problems.append("engines must be a list")
    else:
        for k, e in enumerate(raw["engines"]):
            spec = _read_engine(problems, f"engines[{k}]", e)
            if spec is not None:
                engines.append(spec)
    slo_raw = raw["slo"]
    slo: SLO
    if not isinstance(slo_raw, dict):
        problems.append("slo must be an object")
        slo = SLO(ttft_s=0.0, tpot_s=0.0)
    else:
        _check_unknown(problems, "slo", slo_raw, _SLO_KEYS)
        slo = SLO(
            ttft_s=_read_float(problems, "slo.ttft_s", slo_raw.get("ttft_s")),
            tpot_s=_read_float(problems, "slo.tpot_s", slo_raw.get("tpot_s")),
            router_overhead_s=_read_float(
                problems,
                "slo.router_overhead_s",
                slo_raw.get("router_overhead_s", _SLO["router_overhead_s"]),
            ),
            origin=_read_str(problems, "slo.origin", slo_raw.get("origin", _SLO["origin"])),
        )
    controller_raw = _read_section(problems, raw, "controller")
    serving_raw = _read_section(problems, raw, "serving")
    engine_raw = _read_section(problems, raw, "engine")
    recovery_raw = _read_section(problems, raw, "recovery")
    profiles_raw = _read_section(problems, raw, "profiles")
    _check_unknown(problems, "controller", controller_raw, _CONTROLLER_KEYS)
    _check_unknown(problems, "serving", serving_raw, _SERVING_KEYS)
    _check_unknown(problems, "engine", engine_raw, _ENGINE_KEYS)
    _check_unknown(problems, "recovery", recovery_raw, _RECOVERY_KEYS)
    _check_unknown(problems, "profiles", profiles_raw, _PROFILE_KEYS)

    thr_raw = _read_nested_section(problems, controller_raw, "thresholds", "controller.thresholds")
    _check_unknown(problems, "controller.thresholds", thr_raw, _THRESHOLD_KEYS)
    thresholds = Thresholds(
        expand=_read_float(
            problems, "controller.thresholds.expand", thr_raw.get("expand", _THRESHOLDS["expand"])
        ),
        shrink=_read_float(
            problems, "controller.thresholds.shrink", thr_raw.get("shrink", _THRESHOLDS["shrink"])
        ),
        cooldown_s=_read_float(
            problems,
            "controller.thresholds.cooldown_s",
            thr_raw.get("cooldown_s", _THRESHOLDS["cooldown_s"]),
        ),
        sustained_intervals=_read_int(
            problems,
            "controller.thresholds.sustained_intervals",
            thr_raw.get("sustained_intervals", _THRESHOLDS["sustained_intervals"]),
        ),
        dwell_s=_read_float(
            problems,
            "controller.thresholds.dwell_s",
            thr_raw.get("dwell_s", _THRESHOLDS["dwell_s"]),
        ),
        panic_ratio=_read_float(
            problems,
            "controller.thresholds.panic_ratio",
            thr_raw.get("panic_ratio", _THRESHOLDS["panic_ratio"]),
        ),
        flip_resident_guard=_read_int(
            problems,
            "controller.thresholds.flip_resident_guard",
            thr_raw.get("flip_resident_guard", _THRESHOLDS["flip_resident_guard"]),
        ),
    )
    reactive_raw = _read_nested_section(problems, controller_raw, "reactive", "controller.reactive")
    reactive_keys = {
        f.name.removeprefix("reactive_")
        for f in fields(FleetConfig)
        if f.name.startswith("reactive_")
    }
    _check_unknown(problems, "controller.reactive", reactive_raw, reactive_keys)
    health_raw = _read_nested_section(problems, recovery_raw, "health", "recovery.health")
    _check_unknown(problems, "recovery.health", health_raw, _HEALTH_KEYS)
    serving_keys = {f.name for f in fields(ServingPolicy)}
    serving = ServingPolicy(**{k: v for k, v in serving_raw.items() if k in serving_keys})
    try:
        serving.validate()
    except ValueError as exc:
        problems.append(str(exc))
    advisory = _read_bool(
        problems, "controller.advisory", controller_raw.get("advisory", _FLEET["advisory"])
    )
    min_prefill = _read_int(
        problems, "controller.min_prefill", controller_raw.get("min_prefill", _FLEET["min_prefill"])
    )
    min_decode = _read_int(
        problems, "controller.min_decode", controller_raw.get("min_decode", _FLEET["min_decode"])
    )
    profile_validation = ProfileValidationPolicy(
        max_decode_fit_mape=_read_float(
            problems,
            "profiles.max_decode_fit_mape",
            profiles_raw.get("max_decode_fit_mape", _PROFILE_VALIDATION["max_decode_fit_mape"]),
        ),
        max_decode_cv_mape=_read_float(
            problems,
            "profiles.max_decode_cv_mape",
            profiles_raw.get("max_decode_cv_mape", _PROFILE_VALIDATION["max_decode_cv_mape"]),
        ),
    )
    hardware_raw = raw.get("hardware")
    if hardware_raw is not None and not isinstance(hardware_raw, dict):
        problems.append("hardware must be an object")
        hardware_raw = None
    hardware: HardwareSpec | None = None
    if hardware_raw is not None:
        _check_unknown(problems, "hardware", hardware_raw, _HARDWARE_KEYS)
        accelerator = hardware_raw.get("accelerator")
        if not isinstance(accelerator, str):
            problems.append("hardware.accelerator must be a string")
            accelerator = ""
        hardware = HardwareSpec(
            accelerator=accelerator,
            accelerators_per_engine=_read_int(
                problems,
                "hardware.accelerators_per_engine",
                hardware_raw.get("accelerators_per_engine"),
            ),
            tensor_parallel=_read_int(
                problems, "hardware.tensor_parallel", hardware_raw.get("tensor_parallel")
            ),
        )
    contract_raw = raw.get("engine_contract")
    if contract_raw is not None and not isinstance(contract_raw, dict):
        problems.append("engine_contract must be an object")
        contract_raw = None
    engine_contract: EngineContract | None = None
    if contract_raw is not None:
        _check_unknown(problems, "engine_contract", contract_raw, _ENGINE_CONTRACT_KEYS)
        attested = attested_contract_fields(str(engine_raw.get("backend", _FLEET["backend"])))
        # A backend without a handshake check leaves the field null.
        handshake_checked = checks_handshake(attested)
        handshake_raw = contract_raw.get("enforce_handshake_compat", handshake_checked or None)
        handshake = (
            None
            if handshake_raw is None and not handshake_checked
            else _read_bool(problems, "engine_contract.enforce_handshake_compat", handshake_raw)
        )
        for name in CONTRACT_LAYOUT_FLAGS:
            value = contract_raw.get(name)
            if value is not None and not isinstance(value, bool):
                problems.append(f"engine_contract.{name} must be a boolean or null")
        engine_contract = EngineContract(
            engine_version=_read_str(
                problems,
                "engine_contract.engine_version",
                contract_raw.get("engine_version", _CONTRACT["engine_version"]),
            ),
            image_digest=_read_str(
                problems,
                "engine_contract.image_digest",
                contract_raw.get("image_digest", _CONTRACT["image_digest"]),
            ),
            transfer_version=_read_str(
                problems,
                "engine_contract.transfer_version",
                contract_raw.get("transfer_version", _CONTRACT["transfer_version"]),
            ),
            connector_version=_read_int(
                problems,
                "engine_contract.connector_version",
                contract_raw.get("connector_version", _CONTRACT["connector_version"]),
            ),
            model_architecture=_read_str(
                problems,
                "engine_contract.model_architecture",
                contract_raw.get("model_architecture", _CONTRACT["model_architecture"]),
            ),
            model_dtype=_read_str(
                problems,
                "engine_contract.model_dtype",
                contract_raw.get("model_dtype", _CONTRACT["model_dtype"]),
            ),
            kv_heads=_read_int(
                problems,
                "engine_contract.kv_heads",
                contract_raw.get("kv_heads", _CONTRACT["kv_heads"]),
            ),
            head_size=_read_int(
                problems,
                "engine_contract.head_size",
                contract_raw.get("head_size", _CONTRACT["head_size"]),
            ),
            hidden_layers=_read_int(
                problems,
                "engine_contract.hidden_layers",
                contract_raw.get("hidden_layers", _CONTRACT["hidden_layers"]),
            ),
            attention_backend=_read_str(
                problems,
                "engine_contract.attention_backend",
                contract_raw.get("attention_backend", _CONTRACT["attention_backend"]),
            ),
            kv_cache_dtype=_read_str(
                problems,
                "engine_contract.kv_cache_dtype",
                contract_raw.get("kv_cache_dtype", _CONTRACT["kv_cache_dtype"]),
            ),
            cross_layers_blocks=contract_raw.get("cross_layers_blocks"),
            hybrid_kv_cache_manager=contract_raw.get("hybrid_kv_cache_manager"),
            connector=_read_str(
                problems,
                "engine_contract.connector",
                contract_raw.get("connector", _contract_connector(engine_raw)),
            ),
            kv_role=_read_str(
                problems,
                "engine_contract.kv_role",
                contract_raw.get("kv_role", _CONTRACT["kv_role"]),
            ),
            transfer_mode=_read_str(
                problems,
                "engine_contract.transfer_mode",
                contract_raw.get("transfer_mode", _CONTRACT["transfer_mode"]),
            ),
            speculative_config=_read_str(
                problems,
                "engine_contract.speculative_config",
                contract_raw.get("speculative_config", _CONTRACT["speculative_config"]),
            ),
            enforce_handshake_compat=handshake,
        )
    calibration_path_value = _read_str(
        problems,
        "engine.first_token_calibration_path",
        engine_raw.get("first_token_calibration_path", ""),
    )
    cfg = FleetConfig(
        model=_read_str(problems, "model", raw["model"]),
        engines=engines,
        slo=slo,
        thresholds=thresholds,
        monitor_interval_s=_read_float(
            problems,
            "controller.monitor_interval_s",
            controller_raw.get("monitor_interval_s", _FLEET["monitor_interval_s"]),
        ),
        monitor_failure_limit=_read_int(
            problems,
            "controller.monitor_failure_limit",
            controller_raw.get("monitor_failure_limit", _FLEET["monitor_failure_limit"]),
        ),
        advisory=advisory,
        admission=_read_str(
            problems, "serving.admission", serving_raw.get("admission", _FLEET["admission"])
        ),
        admission_margin=_read_float(
            problems,
            "serving.admission_margin",
            serving_raw.get("admission_margin", _FLEET["admission_margin"]),
        ),
        reactive_window_s=_read_float(
            problems,
            "controller.reactive.window_s",
            reactive_raw.get("window_s", _FLEET["reactive_window_s"]),
        ),
        reactive_evidence_span_s=_read_float(
            problems,
            "controller.reactive.evidence_span_s",
            reactive_raw.get("evidence_span_s", _FLEET["reactive_evidence_span_s"]),
        ),
        reactive_evidence_max_span_s=_read_float(
            problems,
            "controller.reactive.evidence_max_span_s",
            reactive_raw.get("evidence_max_span_s", _FLEET["reactive_evidence_max_span_s"]),
        ),
        reactive_evidence_min_arrivals=_read_int(
            problems,
            "controller.reactive.evidence_min_arrivals",
            reactive_raw.get("evidence_min_arrivals", _FLEET["reactive_evidence_min_arrivals"]),
        ),
        reactive_demand_rise_tolerance=_read_float(
            problems,
            "controller.reactive.demand_rise_tolerance",
            reactive_raw.get("demand_rise_tolerance", _FLEET["reactive_demand_rise_tolerance"]),
        ),
        reactive_confirmations=_read_int(
            problems,
            "controller.reactive.confirmations",
            reactive_raw.get("confirmations", _FLEET["reactive_confirmations"]),
        ),
        reactive_utilization=_read_float(
            problems,
            "controller.reactive.utilization",
            reactive_raw.get("utilization", _FLEET["reactive_utilization"]),
        ),
        reactive_min_arrivals=_read_int(
            problems,
            "controller.reactive.min_arrivals",
            reactive_raw.get("min_arrivals", _FLEET["reactive_min_arrivals"]),
        ),
        reactive_demand_floor=_read_float(
            problems,
            "controller.reactive.demand_floor",
            reactive_raw.get("demand_floor", _FLEET["reactive_demand_floor"]),
        ),
        reactive_movement_margin=_read_float(
            problems,
            "controller.reactive.movement_margin",
            reactive_raw.get("movement_margin", _FLEET["reactive_movement_margin"]),
        ),
        reactive_step_s=_read_float(
            problems,
            "controller.reactive.step_s",
            reactive_raw.get("step_s", _FLEET["reactive_step_s"]),
        ),
        reactive_decode_correction_min=_read_float(
            problems,
            "controller.reactive.decode_correction_min",
            reactive_raw.get("decode_correction_min", _FLEET["reactive_decode_correction_min"]),
        ),
        reactive_decode_correction_max=_read_float(
            problems,
            "controller.reactive.decode_correction_max",
            reactive_raw.get("decode_correction_max", _FLEET["reactive_decode_correction_max"]),
        ),
        reactive_decode_correction_alpha=_read_float(
            problems,
            "controller.reactive.decode_correction_alpha",
            reactive_raw.get("decode_correction_alpha", _FLEET["reactive_decode_correction_alpha"]),
        ),
        reactive_decode_correction_min_samples=_read_int(
            problems,
            "controller.reactive.decode_correction_min_samples",
            reactive_raw.get(
                "decode_correction_min_samples", _FLEET["reactive_decode_correction_min_samples"]
            ),
        ),
        reactive_decode_recovery=_read_bool(
            problems,
            "controller.reactive.decode_recovery",
            reactive_raw.get("decode_recovery", _FLEET["reactive_decode_recovery"]),
        ),
        health_window_s=_read_float(
            problems,
            "recovery.health.window_s",
            health_raw.get("window_s", _FLEET["health_window_s"]),
        ),
        health_drift_band=_read_float(
            problems,
            "recovery.health.drift_band",
            health_raw.get("drift_band", _FLEET["health_drift_band"]),
        ),
        health_min_samples=_read_int(
            problems,
            "recovery.health.min_samples",
            health_raw.get("min_samples", _FLEET["health_min_samples"]),
        ),
        health_probation_windows=_read_int(
            problems,
            "recovery.health.probation_windows",
            health_raw.get("probation_windows", _FLEET["health_probation_windows"]),
        ),
        health_evict_windows=_read_int(
            problems,
            "recovery.health.evict_windows",
            health_raw.get("evict_windows", _FLEET["health_evict_windows"]),
        ),
        health_recovery_windows=_read_int(
            problems,
            "recovery.health.recovery_windows",
            health_raw.get("recovery_windows", _FLEET["health_recovery_windows"]),
        ),
        health_probation_penalty_s=_read_float(
            problems,
            "recovery.health.probation_penalty_s",
            health_raw.get("probation_penalty_s", _FLEET["health_probation_penalty_s"]),
        ),
        health_relative_band=_read_float(
            problems,
            "recovery.health.relative_band",
            health_raw.get("relative_band", _FLEET["health_relative_band"]),
        ),
        eject_after=_read_int(
            problems, "recovery.eject_after", recovery_raw.get("eject_after", _FLEET["eject_after"])
        ),
        readmit_every=_read_int(
            problems,
            "recovery.readmit_every",
            recovery_raw.get("readmit_every", _FLEET["readmit_every"]),
        ),
        liveness_every=_read_int(
            problems,
            "recovery.liveness_every",
            recovery_raw.get("liveness_every", _FLEET["liveness_every"]),
        ),
        liveness_misses=_read_int(
            problems,
            "recovery.liveness_misses",
            recovery_raw.get("liveness_misses", _FLEET["liveness_misses"]),
        ),
        engine_restart_policy=_read_str(
            problems,
            "recovery.engine_restart_policy",
            recovery_raw.get("engine_restart_policy", _FLEET["engine_restart_policy"]),
        ),
        tokenize_timeout_s=_read_float(
            problems,
            "engine.tokenize_timeout_s",
            engine_raw.get("tokenize_timeout_s", _FLEET["tokenize_timeout_s"]),
        ),
        max_connections=_read_int(
            problems,
            "serving.max_connections",
            serving_raw.get("max_connections", _FLEET["max_connections"]),
        ),
        serving=serving,
        control_connections=_read_int(
            problems,
            "engine.control_connections",
            engine_raw.get("control_connections", _FLEET["control_connections"]),
        ),
        pool_timeout_s=_read_float(
            problems,
            "engine.pool_timeout_s",
            engine_raw.get("pool_timeout_s", _FLEET["pool_timeout_s"]),
        ),
        connect_timeout_s=_read_float(
            problems,
            "engine.connect_timeout_s",
            engine_raw.get("connect_timeout_s", _FLEET["connect_timeout_s"]),
        ),
        health_timeout_s=_read_float(
            problems,
            "engine.health_timeout_s",
            engine_raw.get("health_timeout_s", _FLEET["health_timeout_s"]),
        ),
        flip_history=_read_int(
            problems,
            "controller.flip_history",
            controller_raw.get("flip_history", _FLEET["flip_history"]),
        ),
        graceful_timeout_s=_read_float(
            problems,
            "serving.graceful_timeout_s",
            serving_raw.get("graceful_timeout_s", _FLEET["graceful_timeout_s"]),
        ),
        profiles_path=Path(
            _read_str(
                problems, "profiles.path", profiles_raw.get("path", str(_FLEET["profiles_path"]))
            )
        ),
        request_timeout_s=_read_float(
            problems,
            "serving.request_timeout_s",
            serving_raw.get("request_timeout_s", _FLEET["request_timeout_s"]),
        ),
        prefill_timeout_s=_read_float(
            problems,
            "serving.prefill_timeout_s",
            serving_raw.get("prefill_timeout_s", _FLEET["prefill_timeout_s"]),
        ),
        chars_per_token=_read_float(
            problems,
            "engine.chars_per_token",
            engine_raw.get("chars_per_token", _FLEET["chars_per_token"]),
        ),
        tokenize=_read_bool(
            problems, "engine.tokenize", engine_raw.get("tokenize", _FLEET["tokenize"])
        ),
        engine_api_key_env=_read_str(
            problems,
            "engine.engine_api_key_env",
            engine_raw.get("engine_api_key_env", _FLEET["engine_api_key_env"]),
        ),
        failure_quarantine_s=_read_float(
            problems,
            "recovery.failure_quarantine_s",
            recovery_raw.get("failure_quarantine_s", _FLEET["failure_quarantine_s"]),
        ),
        decode_read_timeout_s=_read_float(
            problems,
            "engine.decode_read_timeout_s",
            engine_raw.get("decode_read_timeout_s", _FLEET["decode_read_timeout_s"]),
        ),
        first_token_timeout_s=_read_float(
            problems,
            "engine.first_token_timeout_s",
            engine_raw.get("first_token_timeout_s", _FLEET["first_token_timeout_s"]),
        ),
        first_token_calibration_path=Path(calibration_path_value)
        if calibration_path_value
        else None,
        state_path=Path(
            _read_str(
                problems,
                "recovery.state_path",
                recovery_raw.get("state_path", str(_FLEET["state_path"])),
            )
        ),
        resume=_read_bool(
            problems, "recovery.resume", recovery_raw.get("resume", _FLEET["resume"])
        ),
        min_prefill=min_prefill,
        min_decode=min_decode,
        backend=_read_str(problems, "engine.backend", engine_raw.get("backend", _FLEET["backend"])),
        connector=_read_str(
            problems, "engine.connector", engine_raw.get("connector", _FLEET["connector"])
        ),
        dialect=_read_str(problems, "engine.dialect", engine_raw.get("dialect", _FLEET["dialect"])),
        engine_contract=engine_contract,
        hardware=hardware,
        profile_validation=profile_validation,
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


def _read_endpoint(problems: list[str], field: str, raw: object) -> str:
    value = _read_str(problems, field, raw)
    try:
        return resolve_endpoint(value, field)
    except ValueError as exc:
        problems.append(str(exc))
        return ""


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
    """Read one engine entry as the fleet file holds it. Raise ValueError naming each problem.

    With `strict` false, the reader ignores keys that this release does not know.
    """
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
    iid = _read_str(problems, f"{label}.iid", e["iid"])
    url = _read_endpoint(problems, f"{label}.url", e["url"])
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
        attestation_url=_read_endpoint(
            problems,
            f"{label}.attestation_url",
            e.get("attestation_url", _ENGINE["attestation_url"]),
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
    try:
        backend = load_backend(str(engine_raw.get("backend", _FLEET["backend"])))
        name = str(engine_raw.get("connector", backend.default_connector))
        return backend.connector(name).contract_name
    except ValueError:
        return ""


def _reject_constant(name: str) -> NoReturn:
    # Fleet values must be finite. NaN passes every range comparison.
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
