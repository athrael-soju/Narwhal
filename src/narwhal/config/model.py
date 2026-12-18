"""Fleet configuration and the engine, contract and hardware records that it holds."""

from __future__ import annotations

import math
import os
from collections.abc import Collection
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..backends import DEFAULT_BACKEND
from ..backends import load as load_backend
from ..contracts import canonical_digest
from ..scheduling.control import SLO, Thresholds
from ..serving.policy import ServingPolicy
from ..types import Role


@dataclass(frozen=True)
class EngineSpec:
    """Engine of the fleet: its ID, URL, starting role and pin."""

    iid: str
    url: str
    role: Role = Role.DECODE
    pin: bool = False
    attestation_url: str = ""
    shared_device: SharedDeviceAllocation | None = None


@dataclass(frozen=True)
class SharedDeviceAllocation:
    """Share of one GPU allocated to an engine in a group of engines on that GPU."""

    group: str
    gpu_uuid: str
    device_allowance: float
    gpu_memory_utilization: float


@dataclass(frozen=True)
class EngineContract:
    """Engine build, model layout and KV transfer settings that every engine must attest."""

    engine_version: str = ""
    image_digest: str = ""
    transfer_version: str = ""
    connector_version: int = 0
    model_architecture: str = ""
    model_dtype: str = ""
    kv_heads: int = 0
    head_size: int = 0
    hidden_layers: int = 0
    attention_backend: str = ""
    kv_cache_dtype: str = ""
    cross_layers_blocks: bool | None = None
    hybrid_kv_cache_manager: bool | None = None
    connector: str = ""
    kv_role: str = ""
    transfer_mode: str = ""
    speculative_config: str = ""
    enforce_handshake_compat: bool | None = True

    def fields(self) -> dict[str, str | int | bool | None]:
        """Contract fields by name."""
        return asdict(self)

    def fingerprint(self) -> str:
        """Short digest of the contract fields."""
        return canonical_digest(self.fields())[7:23]

    def missing(self, attested: Collection[str] | None = None) -> list[str]:
        """Names of the unset contract fields among those attested by the backend."""
        optional = {
            "transfer_version",
            "connector_version",
            "model_architecture",
            "model_dtype",
            "kv_heads",
            "head_size",
            "hidden_layers",
            "attention_backend",
            "kv_cache_dtype",
            "cross_layers_blocks",
            "hybrid_kv_cache_manager",
            "kv_role",
            "transfer_mode",
            "speculative_config",
        }
        fields = self.fields()
        return sorted(
            key
            for key in optional
            if (attested is None or key in attested)
            and (
                fields[key] is None
                or fields[key] == ""
                or (not isinstance(fields[key], bool) and fields[key] == 0)
            )
        )


CONTRACT_INT_FIELDS = ("connector_version", "kv_heads", "head_size", "hidden_layers")
CONTRACT_LAYOUT_FLAGS = ("cross_layers_blocks", "hybrid_kv_cache_manager")


def attested_contract_fields(backend: str) -> frozenset[str] | None:
    """Contract fields attested by the engines of a backend, or None for an unknown backend."""
    try:
        return load_backend(backend).identity.contract_fields
    except ValueError:
        return None


def checks_handshake(attested: Collection[str] | None) -> bool:
    """Whether the backend attests the handshake compatibility setting."""
    return attested is None or "enforce_handshake_compat" in attested


@dataclass(frozen=True)
class HardwareSpec:
    """Accelerator type and count of each engine."""

    accelerator: str
    accelerators_per_engine: int
    tensor_parallel: int

    def fields(self) -> dict[str, str | int]:
        """Hardware fields by name."""
        return {
            "accelerator": self.accelerator,
            "accelerators_per_engine": self.accelerators_per_engine,
            "tensor_parallel": self.tensor_parallel,
        }


@dataclass(frozen=True)
class ProfileValidationPolicy:
    """Largest decode fit errors accepted from a profile."""

    max_decode_fit_mape: float = 0.05
    max_decode_cv_mape: float = 0.13

    def __post_init__(self) -> None:
        for name in ("max_decode_fit_mape", "max_decode_cv_mape"):
            value = getattr(self, name)
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite, got {value}")


@dataclass
class FleetConfig:
    """Configuration of a fleet: model, engines, latency targets and every router setting."""

    model: str
    engines: list[EngineSpec]
    slo: SLO
    thresholds: Thresholds = field(default_factory=Thresholds)
    monitor_interval_s: float = 1.0
    monitor_failure_limit: int = 5
    advisory: bool = False
    reactive_window_s: float = 120.0
    reactive_evidence_span_s: float = 60.0
    reactive_evidence_max_span_s: float = 120.0
    reactive_evidence_min_arrivals: int = 10
    reactive_demand_rise_tolerance: float = 0.25
    reactive_confirmations: int = 2
    reactive_utilization: float = 0.8
    reactive_min_arrivals: int = 10
    reactive_demand_floor: float = 0.5
    reactive_movement_margin: float = 0.05
    reactive_step_s: float = 5.0
    reactive_decode_correction_min: float = 0.5
    reactive_decode_correction_max: float = 2.0
    reactive_decode_correction_alpha: float = 0.2
    reactive_decode_correction_min_samples: int = 8
    reactive_prefill_correction_min: float = 1.0
    reactive_prefill_correction_max: float = 2.0
    reactive_prefill_correction_alpha: float = 0.2
    reactive_prefill_correction_min_samples: int = 8
    reactive_decode_recovery: bool = False
    eject_after: int = 3
    readmit_every: int = 10
    liveness_every: int = 10
    liveness_misses: int = 2
    engine_restart_policy: str = "individual"
    tokenize_timeout_s: float = 2.0
    max_connections: int = 768
    serving: ServingPolicy = field(default_factory=ServingPolicy)
    control_connections: int = 0
    pool_timeout_s: float = 5.0
    connect_timeout_s: float = 10.0
    health_timeout_s: float = 5.0
    flip_history: int = 1000
    graceful_timeout_s: float = 30.0
    profiles_path: Path = Path("runs/profiles.json")
    request_timeout_s: float = 600.0
    prefill_timeout_s: float = 120.0
    chars_per_token: float = 3.8
    tokenize: bool = True
    engine_api_key_env: str = ""
    decode_read_timeout_s: float = 10.0
    first_token_timeout_s: float = 2.5
    first_token_calibration_path: Path | None = None
    attestation_key_path: Path | None = None
    failure_quarantine_s: float = 0.0
    admission: str = "predictive"
    admission_margin: float = 0.0
    health_window_s: float = 30.0
    health_drift_band: float = 2.0
    health_min_samples: int = 3
    health_probation_windows: int = 3
    health_evict_windows: int = 5
    health_recovery_windows: int = 3
    health_probation_penalty_s: float = 1.5
    health_relative_band: float = 1.5
    state_path: Path = Path("runs/state.json")
    resume: bool = False
    min_prefill: int = 1
    min_decode: int = 1
    opening_prefill: int = 0
    backend: str = DEFAULT_BACKEND
    connector: str = ""
    dialect: str = ""
    engine_contract: EngineContract | None = None
    hardware: HardwareSpec | None = None
    profile_validation: ProfileValidationPolicy = field(default_factory=ProfileValidationPolicy)
    source_sha256: str = field(default="", compare=False, repr=False)

    def __post_init__(self) -> None:
        problems = [
            f"{name} must be finite, got {getattr(self, name)}"
            for name in _FINITE_FLOAT_FIELDS
            if not math.isfinite(getattr(self, name))
        ]
        if problems:
            raise ValueError("; ".join(problems))
        try:
            backend = load_backend(self.backend)
        except ValueError:
            return
        self.connector = self.connector or backend.default_connector
        self.dialect = self.dialect or backend.dialect.name

    def attested_fields(self) -> frozenset[str] | None:
        """Contract fields attested by the engines of the configured backend."""
        return attested_contract_fields(self.backend)

    def contract_missing(self) -> list[str] | None:
        """Names of the unset engine contract fields, or None without an engine contract."""
        if self.engine_contract is None:
            return None
        return self.engine_contract.missing(self.attested_fields())

    @staticmethod
    def load(path: str | Path) -> FleetConfig:
        """Configuration loaded from a fleet file."""
        from .loading import load

        return load(path)

    def resolved_control_connections(self) -> int:
        """Control connection limit, derived from the engine count when it is not configured."""
        if self.control_connections > 0:
            return self.control_connections
        return max(4, 2 * len(self.engines))

    def probe_deadline_s(self) -> float:
        """Deadline of an engine probe in seconds."""
        return max(self.first_token_timeout_s or 0.0, self.health_timeout_s)

    def engine_auth_mode(self) -> str:
        """Name of the way that the router authenticates to the engines."""
        if self.engine_api_key_env:
            return "engine-credential"
        return "boundary"

    def resolve_engine_key(self) -> str | None:
        """Engine API key from the environment, or None when none is configured."""
        if not self.engine_api_key_env:
            return None
        key = os.environ.get(self.engine_api_key_env)
        if not key:
            raise ValueError(
                f"engine_api_key_env {self.engine_api_key_env} is not set in the environment"
            )
        return key

    def engine_headers(self) -> dict[str, str]:
        """Authorization headers sent to the engines."""
        key = self.resolve_engine_key()
        return {"authorization": f"Bearer {key}"} if key is not None else {}

    def validate(self, source: str = "config") -> None:
        """Check the configuration and raise one error that lists every problem."""
        from .validation import validate

        validate(self, source)

    def save(self, path: str | Path) -> None:
        """Write the configuration as a fleet file."""
        from .serialization import save

        save(self, path)

    @staticmethod
    def from_env() -> FleetConfig:
        """Configuration loaded from the fleet file that `NARWHAL_FLEET` names."""
        path = os.environ.get("NARWHAL_FLEET")
        if not path:
            raise RuntimeError("set NARWHAL_FLEET to a fleet config file")
        return FleetConfig.load(path)


_FINITE_FLOAT_FIELDS = (
    "monitor_interval_s",
    "reactive_window_s",
    "reactive_evidence_span_s",
    "reactive_evidence_max_span_s",
    "reactive_demand_rise_tolerance",
    "reactive_utilization",
    "reactive_demand_floor",
    "reactive_movement_margin",
    "reactive_step_s",
    "reactive_decode_correction_min",
    "reactive_decode_correction_max",
    "reactive_decode_correction_alpha",
    "reactive_prefill_correction_min",
    "reactive_prefill_correction_max",
    "reactive_prefill_correction_alpha",
    "tokenize_timeout_s",
    "pool_timeout_s",
    "connect_timeout_s",
    "health_timeout_s",
    "graceful_timeout_s",
    "request_timeout_s",
    "prefill_timeout_s",
    "chars_per_token",
    "decode_read_timeout_s",
    "first_token_timeout_s",
    "failure_quarantine_s",
    "admission_margin",
    "health_window_s",
    "health_drift_band",
    "health_probation_penalty_s",
    "health_relative_band",
)
