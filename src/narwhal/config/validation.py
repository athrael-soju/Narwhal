from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING

from ..backends import load as load_backend
from ..types import RoleModel
from .model import CONTRACT_INT_FIELDS, checks_handshake

if TYPE_CHECKING:
    from .model import FleetConfig, SharedDeviceAllocation


def validate(config: FleetConfig, source: str = "config") -> None:
    """Raise ValueError naming every problem in `config`; fill a zero control_connections."""
    problems: list[str] = []
    _check_limits(config, problems)
    _check_reactive(config, problems)
    _check_health(config, problems)
    _check_backend(config, problems)
    _check_pool_minimums(config, problems)
    _check_contract(config, problems)
    _check_hardware(config, problems)
    _check_shared_devices(config, problems)
    _check_profiles(config, problems)
    if problems:
        raise ValueError(f"{source}: " + "; ".join(problems))


def _check_limits(config: FleetConfig, problems: list[str]) -> None:
    """Check the timeouts, counts and policy names that bound the controller and server."""
    try:
        config.serving.validate()
    except ValueError as exc:
        problems.append(str(exc))
    positive = [
        ("slo.ttft_s", config.slo.ttft_s),
        ("slo.tpot_s", config.slo.tpot_s),
        ("controller.thresholds.expand", config.thresholds.expand),
        ("controller.monitor_interval_s", config.monitor_interval_s),
        ("engine.tokenize_timeout_s", config.tokenize_timeout_s),
        ("engine.pool_timeout_s", config.pool_timeout_s),
        ("engine.connect_timeout_s", config.connect_timeout_s),
        ("engine.health_timeout_s", config.health_timeout_s),
        ("serving.request_timeout_s", config.request_timeout_s),
        ("serving.prefill_timeout_s", config.prefill_timeout_s),
        ("engine.chars_per_token", config.chars_per_token),
        ("engine.first_token_timeout_s", config.first_token_timeout_s),
    ]
    for name, value in positive:
        if value <= 0:
            problems.append(f"{name} must be positive, got {value}")
    for name, value in (
        ("serving.prefill_timeout_s", config.prefill_timeout_s),
        ("engine.first_token_timeout_s", config.first_token_timeout_s),
    ):
        if value > config.request_timeout_s:
            problems.append(
                f"{name} {value} exceeds serving.request_timeout_s "
                f"{config.request_timeout_s}: the request expires before this phase limit"
            )
    not_negative = [
        ("slo.router_overhead_s", config.slo.router_overhead_s),
        ("controller.thresholds.shrink", config.thresholds.shrink),
        ("controller.thresholds.cooldown_s", config.thresholds.cooldown_s),
        ("controller.thresholds.dwell_s", config.thresholds.dwell_s),
        ("controller.reactive.movement_margin", config.reactive_movement_margin),
        ("serving.graceful_timeout_s", config.graceful_timeout_s),
        ("engine.decode_read_timeout_s", config.decode_read_timeout_s),
        # 0 disables the guard. A positive value caps donor residency on flips.
        ("controller.thresholds.flip_resident_guard", config.thresholds.flip_resident_guard),
    ]
    for name, value in not_negative:
        if value < 0:
            problems.append(f"{name} must be nonnegative, got {value}")
    if not float(config.graceful_timeout_s).is_integer():
        problems.append("serving.graceful_timeout_s must be whole seconds")

    if config.thresholds.panic_ratio != 0.0 and config.thresholds.panic_ratio < 1.0:
        problems.append(
            "controller.thresholds.panic_ratio must be 0 (off) or at least 1, "
            f"got {config.thresholds.panic_ratio}"
        )
    at_least_one = [
        ("controller.thresholds.sustained_intervals", config.thresholds.sustained_intervals),
        ("controller.monitor_failure_limit", config.monitor_failure_limit),
        ("recovery.eject_after", config.eject_after),
        ("recovery.readmit_every", config.readmit_every),
        ("recovery.liveness_misses", config.liveness_misses),
        ("serving.max_connections", config.max_connections),
        ("controller.flip_history", config.flip_history),
    ]
    for name, value in at_least_one:
        if value < 1:
            problems.append(f"{name} must be at least 1, got {value}")
    if config.control_connections < 0:
        problems.append(
            f"engine.control_connections must be nonnegative, got {config.control_connections}"
        )
    elif config.control_connections == 0:
        config.control_connections = config.resolved_control_connections()

    if config.slo.origin not in ("configured", "derived"):
        problems.append(f"slo.origin must be 'configured' or 'derived', got {config.slo.origin!r}")
    if config.admission not in ("predictive", "open"):
        problems.append(
            f"serving.admission must be 'predictive' or 'open', got {config.admission!r}"
        )
    if config.admission_margin < 0:
        problems.append(
            f"serving.admission_margin must be nonnegative, got {config.admission_margin}"
        )
    if config.failure_quarantine_s < 0:
        problems.append(
            f"recovery.failure_quarantine_s must be nonnegative, got {config.failure_quarantine_s}"
        )


def _check_reactive(config: FleetConfig, problems: list[str]) -> None:
    """Check the reactive controller's settings and the thresholds band."""
    for name, value in (
        ("controller.reactive.window_s", config.reactive_window_s),
        ("controller.reactive.utilization", config.reactive_utilization),
        ("controller.reactive.demand_floor", config.reactive_demand_floor),
        ("controller.reactive.step_s", config.reactive_step_s),
        ("controller.reactive.evidence_span_s", config.reactive_evidence_span_s),
        ("controller.reactive.evidence_max_span_s", config.reactive_evidence_max_span_s),
    ):
        if value <= 0:
            problems.append(f"{name} must be positive, got {value}")
    for name, value in (
        ("controller.reactive.confirmations", config.reactive_confirmations),
        ("controller.reactive.min_arrivals", config.reactive_min_arrivals),
        ("controller.reactive.evidence_min_arrivals", config.reactive_evidence_min_arrivals),
    ):
        if value < 1:
            problems.append(f"{name} must be at least 1, got {value}")
    if config.reactive_utilization > 1.0:
        problems.append(
            "controller.reactive.utilization is a fraction of an instance, got "
            f"{config.reactive_utilization}"
        )
    if config.reactive_movement_margin >= 1.0:
        problems.append(
            "controller.reactive.movement_margin must be below 1, got "
            f"{config.reactive_movement_margin}"
        )
    if config.reactive_demand_rise_tolerance < 0:
        problems.append(
            "controller.reactive.demand_rise_tolerance must be nonnegative, got "
            f"{config.reactive_demand_rise_tolerance}"
        )
    if config.reactive_evidence_span_s > config.reactive_evidence_max_span_s:
        problems.append(
            f"controller.reactive.evidence_span_s {config.reactive_evidence_span_s} exceeds "
            "controller.reactive.evidence_max_span_s "
            f"{config.reactive_evidence_max_span_s}: the "
            "minimum evidence duration cannot outlast the bounded lookback"
        )
    if config.reactive_evidence_max_span_s > config.reactive_window_s:
        problems.append(
            "controller.reactive.evidence_max_span_s "
            f"{config.reactive_evidence_max_span_s} exceeds controller.reactive.window_s "
            f"{config.reactive_window_s}: a demand window shorter "
            "than the bounded evidence lookback cannot collect it"
        )
    if config.reactive_decode_correction_min <= 0:
        problems.append(
            "controller.reactive.decode_correction_min must be positive, got "
            f"{config.reactive_decode_correction_min}"
        )
    if config.reactive_decode_correction_max < config.reactive_decode_correction_min:
        problems.append(
            "controller.reactive.decode_correction_max must be at least "
            "controller.reactive.decode_correction_min"
        )
    if not 0 < config.reactive_decode_correction_alpha <= 1:
        problems.append(
            "controller.reactive.decode_correction_alpha must be in (0, 1], got "
            f"{config.reactive_decode_correction_alpha}"
        )
    if config.reactive_decode_correction_min_samples < 1:
        problems.append("controller.reactive.decode_correction_min_samples must be at least 1")
    if config.thresholds.shrink >= config.thresholds.expand:
        problems.append(
            f"controller.thresholds.shrink {config.thresholds.shrink} must be below "
            "controller.thresholds.expand "
            f"{config.thresholds.expand}: the band between them is where the "
            f"pool holds still"
        )


def _check_health(config: FleetConfig, problems: list[str]) -> None:
    """Check the engine health classifier's settings."""
    # A drift band of 1.0 classifies the profiled baseline as degraded.
    if config.health_drift_band <= 1.0:
        problems.append(
            f"recovery.health.drift_band must exceed 1.0, got {config.health_drift_band}"
        )
    for name, value in (
        ("recovery.health.window_s", config.health_window_s),
        ("recovery.health.min_samples", config.health_min_samples),
        ("recovery.health.probation_windows", config.health_probation_windows),
        ("recovery.health.evict_windows", config.health_evict_windows),
        ("recovery.health.recovery_windows", config.health_recovery_windows),
    ):
        if value < 1:
            problems.append(f"{name} must be at least 1, got {value}")
    # Nominal count is one residual per engine per monitor pass; slow passes leave fewer.
    if config.monitor_interval_s > 0 and config.health_window_s >= 1:
        nominal_samples = math.floor(config.health_window_s / config.monitor_interval_s)
        if nominal_samples < config.health_min_samples:
            problems.append(
                f"recovery.health.min_samples {config.health_min_samples} exceeds the nominal "
                f"{nominal_samples} samples per recovery.health.window_s "
                f"{config.health_window_s} at controller.monitor_interval_s "
                f"{config.monitor_interval_s}"
            )
    if config.health_evict_windows < config.health_probation_windows:
        problems.append(
            f"recovery.health.evict_windows {config.health_evict_windows} is below "
            "recovery.health.probation_windows "
            f"{config.health_probation_windows}: ejection "
            "is only reachable after probation"
        )
    if config.health_probation_penalty_s < 0:
        problems.append(
            "recovery.health.probation_penalty_s must be nonnegative, got "
            f"{config.health_probation_penalty_s}"
        )
    if config.health_relative_band < 0:
        problems.append(
            f"recovery.health.relative_band must be nonnegative, got {config.health_relative_band}"
        )


def _check_backend(config: FleetConfig, problems: list[str]) -> None:
    """Check that the backend, connector and dialect exist and fit the engines."""
    try:
        backend = load_backend(config.backend)
    except ValueError as exc:
        problems.append(str(exc))
    else:
        try:
            backend.connector(config.connector)
        except ValueError as exc:
            problems.append(str(exc))
        else:
            model = backend.role_switcher(config.connector).model
            if model is RoleModel.FIXED and not all(spec.pin for spec in config.engines):
                problems.append(
                    f"engine.connector {config.connector!r} keeps {backend.label} engine roles "
                    "fixed; set pin on every engine"
                )
            if config.serving.prefill_on_decode is True and model is not RoleModel.ROUTER:
                problems.append(
                    f"serving.prefill_on_decode needs engines that serve either leg; "
                    f"engine.connector {config.connector!r} binds each {backend.label} engine "
                    "to its role"
                )
        if config.dialect != backend.dialect.name:
            problems.append(
                f"backend {backend.name!r} has no dialect {config.dialect!r}: "
                f"its dialect is {backend.dialect.name}"
            )


def _check_pool_minimums(config: FleetConfig, problems: list[str]) -> None:
    """Check the role pool minimums against each other and the fleet size."""
    if not isinstance(config.advisory, bool):
        problems.append("controller.advisory must be a boolean")
    if not isinstance(config.reactive_decode_recovery, bool):
        problems.append("controller.reactive.decode_recovery must be a boolean")
    if not isinstance(config.min_prefill, int) or isinstance(config.min_prefill, bool):
        problems.append("controller.min_prefill must be an integer")
    elif config.min_prefill < 1:
        problems.append(f"controller.min_prefill must be at least 1, got {config.min_prefill}")
    if not isinstance(config.min_decode, int) or isinstance(config.min_decode, bool):
        problems.append("controller.min_decode must be an integer")
    elif config.min_decode < 1:
        problems.append(f"controller.min_decode must be at least 1, got {config.min_decode}")
    if (
        isinstance(config.min_prefill, int)
        and not isinstance(config.min_prefill, bool)
        and isinstance(config.min_decode, int)
        and not isinstance(config.min_decode, bool)
        and config.min_prefill >= 1
        and config.min_decode >= 1
        and config.engines
        and config.min_prefill + config.min_decode > len(config.engines)
        and not (len(config.engines) == 1 and config.min_prefill == 1 and config.min_decode == 1)
    ):
        if config.min_decode == 1:
            problems.append(
                f"controller.min_prefill {config.min_prefill} permits zero decode engines "
                f"in a fleet of {len(config.engines)}; at most {len(config.engines) - 1}"
            )
        else:
            problems.append(
                f"controller.min_prefill {config.min_prefill} plus controller.min_decode "
                f"{config.min_decode} "
                f"exceeds the fleet size {len(config.engines)}"
            )


def _check_contract(config: FleetConfig, problems: list[str]) -> None:
    """Check the engine contract and the whole-wave restart policy it enables."""
    if config.engine_restart_policy not in ("individual", "whole_wave"):
        problems.append("recovery.engine_restart_policy must be 'individual' or 'whole_wave'")
    if config.engine_restart_policy == "whole_wave":
        if config.engine_contract is None or config.contract_missing():
            problems.append(
                "recovery.engine_restart_policy whole_wave requires a complete engine_contract"
            )
        if config.liveness_every <= 0:
            problems.append(
                "recovery.engine_restart_policy whole_wave requires recovery.liveness_every > 0"
            )
    if config.engine_contract is not None:
        contract = config.engine_contract
        if not contract.engine_version:
            problems.append("engine_contract.engine_version is required")
        if not contract.connector:
            problems.append("engine_contract.connector is required")
        attested = config.attested_fields()
        if checks_handshake(attested) and contract.enforce_handshake_compat is not True:
            problems.append(
                "engine_contract.enforce_handshake_compat must stay true; "
                "disabling the connector's compatibility check permits silent corruption"
            )
        if attested is not None:
            problems.extend(
                f"engine_contract.{name} is not attested by backend {config.backend!r}; "
                "leave it unset"
                for name, value in contract.fields().items()
                if name not in attested and value not in (None, "", 0)
            )
        if contract.image_digest and not re.fullmatch(
            r"sha256:[0-9a-f]{64}", contract.image_digest
        ):
            problems.append(
                "engine_contract.image_digest must be an immutable sha256:<64 hex> digest"
            )
        problems.extend(
            f"engine_contract.{name} must be nonnegative"
            for name in CONTRACT_INT_FIELDS
            if getattr(contract, name) < 0
        )


def _check_hardware(config: FleetConfig, problems: list[str]) -> None:
    """Check the declared accelerator layout."""
    if config.hardware is not None:
        if not config.hardware.accelerator:
            problems.append("hardware.accelerator is required")
        if config.hardware.accelerators_per_engine < 1:
            problems.append("hardware.accelerators_per_engine must be at least 1")
        if config.hardware.tensor_parallel < 1:
            problems.append("hardware.tensor_parallel must be at least 1")
        elif config.hardware.tensor_parallel > config.hardware.accelerators_per_engine:
            problems.append(
                "hardware.tensor_parallel cannot exceed hardware.accelerators_per_engine"
            )


def _check_shared_devices(config: FleetConfig, problems: list[str]) -> None:
    """Check each engine's shared-device allocation and the groups they form."""
    shared_groups: dict[str, list[tuple[str, SharedDeviceAllocation]]] = {}
    for engine in config.engines:
        allocation = engine.shared_device
        if allocation is None:
            continue
        if not allocation.group or not allocation.gpu_uuid:
            problems.append(f"{engine.iid}: shared_device requires group and gpu_uuid")
        for name in ("device_allowance", "gpu_memory_utilization"):
            fraction = getattr(allocation, name)
            if not math.isfinite(fraction) or not 0 < fraction <= 1:
                problems.append(f"{engine.iid}: shared_device.{name} must be above 0 and at most 1")
        shared_groups.setdefault(allocation.group, []).append((engine.iid, allocation))
    for group, members in shared_groups.items():
        identities = {(a.gpu_uuid, a.device_allowance) for _, a in members}
        if len(identities) != 1:
            problems.append(f"shared_device group {group}: GPU identity or allowance differs")
        if not 2 <= len(members) <= 8:
            problems.append(f"shared_device group {group}: requires two to eight engines")
        if (
            sum(a.gpu_memory_utilization for _, a in members)
            > members[0][1].device_allowance + 1e-12
        ):
            problems.append(f"shared_device group {group}: memory budgets exceed device allowance")


def _check_profiles(config: FleetConfig, problems: list[str]) -> None:
    """Check the profile fit limits."""
    for name, value in (
        (
            "profiles.max_decode_fit_mape",
            config.profile_validation.max_decode_fit_mape,
        ),
        (
            "profiles.max_decode_cv_mape",
            config.profile_validation.max_decode_cv_mape,
        ),
    ):
        if value <= 0:
            problems.append(f"{name} must be positive, got {value}")
    # Fit error above the movement margin can pass as a projected improvement.
    if config.profile_validation.max_decode_fit_mape > config.reactive_movement_margin:
        problems.append(
            "profiles.max_decode_fit_mape "
            f"{config.profile_validation.max_decode_fit_mape} "
            "exceeds controller.reactive.movement_margin "
            f"{config.reactive_movement_margin}"
        )
