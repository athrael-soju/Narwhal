from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class HealthOut(BaseModel):
    model_config = ConfigDict(json_schema_extra={"description": "Health response."})

    status: str
    instances: int
    available_instances: int


class ModelOut(BaseModel):
    model_config = ConfigDict(json_schema_extra={"description": "OpenAI model entry."})

    id: str
    object: str
    owned_by: str


class ModelsOut(BaseModel):
    model_config = ConfigDict(json_schema_extra={"description": "OpenAI model list."})

    object: str
    data: list[ModelOut]


class AdmissionOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "Admission occupancy, saturation signals and refusal counts.\n"
                "\n"
                "`inflight` counts requests holding one of the `limit` admission "
                "seats. `rejected`\n"
                "counts requests rejected at the in-flight limit, by router "
                "saturation, or while the\n"
                "router is not ready. `refused` counts requests that predictive "
                "admission refused for a\n"
                "projected TTFT or decode SLO miss before dispatch."
            )
        }
    )

    inflight: int
    queued: int = 0
    queue_capacity: int = 0
    queue_high_water: int = 0
    waiting_prefill: int = 0
    waiting_decode: int = 0
    limit: int
    loop_lag_s: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    sizing_delay_s: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    saturation_threshold_s: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    rejected: int
    refused: int
    standby_refusals: dict[str, int] = Field(default_factory=dict)
    engine_auth: str = "boundary"
    mode: str = "predictive"
    margin: float = 0.0


class AttemptFailuresOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": "Failed attempts in one request phase for one failure reason."
        }
    )

    phase: str
    reason: str
    count: int


class EngineSeatsOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "One engine's seats. `0` means the engine has no seat limit for that phase."
            )
        }
    )

    prefill: int = 0
    decode: int = 0
    sequence_limit: int | None = None


class SeatsOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "Per-engine seats and the mean sized input length that sets prefill seats."
            )
        }
    )

    mean_input_len: float | None = None
    engines: dict[str, EngineSeatsOut] = Field(default_factory=dict)


class EngineHandoffOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "One producer's attested KV lease and the handoff bound derived from "
                "it.\n"
                "\n"
                "`null` values mean the engine's attestation records no lease, and "
                "the request\n"
                "deadline bounds its handoffs."
            )
        }
    )

    kv_lease_s: int | None = None
    renewal_s: int | None = None
    bound_s: float | None = None


class ServingOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "Accounting for HTTP retention and physical attempts across original requests."
            )
        }
    )

    http_retained: int = 0
    http_retained_limit: int = 0
    http_retained_high_water: int = 0
    prefill_attempts: int = 0
    decode_attempts: int = 0
    retry_attempts: int = 0
    retry_credits: float = 0.0
    retry_credits_spent: int = 0
    retry_denied: int = 0
    served_after_retry: int = 0
    attempt_failures: list[AttemptFailuresOut] = Field(default_factory=list)
    decode_tokens_observed: int = 0
    output_tokens: int = 0
    upstream_seconds: dict[str, float] = Field(default_factory=dict)


class HttpPoolsOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "Engine HTTP pools: a bounded pool for data legs and a reserved pool "
                "for control probes.\n"
                "\n"
                "`pool_timeout_s` is the maximum wait for a connection slot on "
                "either pool."
            )
        }
    )

    data_connections: int
    control_connections: int
    pool_timeout_s: float


class PoolsOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": "Engine IDs grouped by current role."}
    )

    prefill: list[str]
    decode: list[str]


class LoadOut(BaseModel):
    model_config = ConfigDict(json_schema_extra={"description": "SLO-relative load for each pool."})

    prefill: float
    decode: float


class ThresholdsOut(BaseModel):
    model_config = ConfigDict(json_schema_extra={"description": "Active controller thresholds."})

    expand: float
    shrink: float
    cooldown_s: float
    sustained_intervals: int
    dwell_s: float
    panic_ratio: float


class SLOOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "Latency targets used by placement and control, and where they came "
                "from.\n"
                "\n"
                "The source is the fleet's own targets, or targets `fleet-limits` "
                "derived from the profiles and\n"
                "calibration."
            )
        }
    )

    ttft_s: float
    tpot_s: float
    origin: Literal["configured", "derived"] = "configured"


class ResidentOut(BaseModel):
    model_config = ConfigDict(json_schema_extra={"description": "In-flight counts for one engine."})

    prefill: int
    decode: int


class FlipOut(BaseModel):
    model_config = ConfigDict(json_schema_extra={"description": "Completed role change."})

    at: float
    iid: str
    to: str
    by: str
    prefill_inflight: int
    decode_inflight: int
    drained_s: float | None


class FlipRefusedOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": "Role change refused by a controller guard."}
    )

    at: float
    to: str
    why: str


class AttainmentOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "SLO outcome counts in `bucket_s` time buckets retained for "
                "`retained_s` seconds.\n"
                "\n"
                "Prune counters track expired buckets and their outcomes."
            )
        }
    )

    bucket_s: float = 0.0
    retained_s: float = 0.0
    covered_s: float = 0.0
    buckets: int = 0
    outcomes: int = 0
    pruned_buckets: int = 0
    pruned_outcomes: int = 0


class DemandEvidenceOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "Demand estimates, window coverage and risk events.\n"
                "\n"
                "They decide whether a decode engine can move to prefill."
            )
        }
    )

    span_s: float = 0.0
    arrivals: int = 0
    required_span_s: float = 0.0
    required_arrivals: int = 0
    max_span_s: float = 0.0
    closed: bool = False
    risk_kind: str | None = None
    risk_age_s: float | None = None
    risk_events: dict[str, int] = Field(default_factory=dict)
    short_decode_engines: float | None = None
    long_decode_engines: float | None = None
    trend_ratio: float | None = None
    envelope_decode_engines: float | None = None
    blocked_gate: str = "none"


class MonitoringStageOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "Failure ledger for one monitoring stage.\n"
                "\n"
                "`last_class` carries no exception message. `last_at` is on the "
                "router's monotonic clock."
            )
        }
    )

    failures: int = 0
    consecutive: int = 0
    last_class: str | None = None
    last_at: float | None = None


class MonitoringOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "Monitoring-loop failure accounting and the degraded admission gate.\n"
                "\n"
                "While `core_consecutive` is at or above `monitor_failure_limit`, "
                "`degraded` is true\n"
                "and `reason` is the streak's first failure as `<class>:<stage>`."
            )
        }
    )

    degraded: bool = False
    reason: str | None = None
    core_consecutive: int = 0
    core_failures: int = 0
    event_loop_lag_s: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    event_loop_lag_high_water_s: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    event_loop_busy_s: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    stages: dict[str, MonitoringStageOut] = Field(default_factory=dict)


class DecodeFloorOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": "Live decode capacity and floor recovery."}
    )

    min_decode: int = 1
    live_decode: int = 0
    below_floor: bool = False
    restoration_moves: int = 0


class ControllerDecisionOut(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "Most recent proposed or applied controller split."},
    )

    at: float
    prefill: int
    decode: int
    by: str
    reason: str
    result: str
    applied: bool
    current_prefill: int | None = None
    current_decode: int | None = None
    prefill_work: float | None = None
    decode_work: float | None = None
    projected_ttft_ratio: float | None = None
    projected_tpot_ratio: float | None = None
    projected_decode_wait_ratio: float | None = None
    objective: float | None = None
    objective_delta: float | None = None
    decode_tokens_per_engine: float | None = None
    decode_slo_capacity_tokens: float | None = None
    decode_kv_capacity_tokens: float | None = None
    decode_request_limit: int | None = None
    decode_requests_per_engine: float | None = None
    pending_decode_requests: int | None = None
    pending_decode_tokens: float | None = None
    decode_profile_covered: bool | None = None
    decode_correction: float | None = None
    arrivals: int | None = None
    output_observations: int | None = None
    demand_complete: bool | None = None
    arrivals_beyond_profile: int | None = None
    unsized_offers: int | None = None
    decision_basis: str | None = None
    observed_prefill_ratio: float | None = None
    recovery_prefill_ratio: float | None = None
    observed_decode_ratio: float | None = None
    recovery_decode_ratio: float | None = None
    eligibility_rule: str | None = None
    demand_horizon_s: float | None = None
    steady_horizon_s: float | None = None
    steady_prefill_work: float | None = None
    steady_decode_work: float | None = None
    steady_demand_s: float | None = None
    departure_age_s: float | None = None
    departure_reverses: bool | None = None
    confirmations: int | None = None
    required_confirmations: int | None = None
    trigger_rid: str | None = None
    projected_ttft_s: float | None = None
    ttft_slo_s: float | None = None
    trigger_projected_ttft_ratio: float | None = None
    resident_prefill_s: float | None = None
    queued_prefill_s: float | None = None
    waiting_prefill: int | None = None
    initial_projected_ttft_s: float | None = None
    urgent_signals: int | None = None
    event_to_evaluation_s: float | None = None
    candidate_projected_ttft_s: float | None = None
    candidate_projected_ttft_ratio: float | None = None
    projected_ttft_improvement_s: float | None = None
    current_decode_ratio: float | None = None
    candidate_decode_ratio: float | None = None
    projected_decode_improvement: float | None = None
    decode_capacity_safe: bool | None = None
    role_floors_safe: bool | None = None
    source_pressure_safe: bool | None = None
    evidence_span_s: float | None = None
    evidence_arrivals: int | None = None
    evidence_required_span_s: float | None = None
    evidence_required_arrivals: int | None = None
    evidence_max_span_s: float | None = None
    evidence_closed: bool | None = None
    risk_kind: str | None = None
    risk_age_s: float | None = None
    evidence_short_decode_engines: float | None = None
    evidence_long_decode_engines: float | None = None
    evidence_trend_ratio: float | None = None
    evidence_envelope_decode_engines: float | None = None
    evidence_blocked_gate: str | None = None


class ControlOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": "Controller mode, latest decision, and process-lifetime event totals."
        }
    )

    advisory: bool = False
    last_decision: ControllerDecisionOut | None = None
    decisions: dict[str, int] = Field(default_factory=dict)
    flips: dict[str, int] = Field(default_factory=dict)
    flip_reversals: int = 0
    flips_refused: int = 0
    flip_inflight: dict[str, int] = Field(default_factory=dict)


class BelowFloorOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": "Current and cumulative prefill-floor breach state."}
    )

    active: bool
    live_prefill: int
    since: float | None = None
    breaches: int = 0
    cumulative_s: float = 0.0


class MembershipStateOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "The membership generation and the join and leave outcomes since process start."
            )
        }
    )

    generation: int = 0
    joins: dict[str, int] = Field(default_factory=dict)
    leaves: dict[str, int] = Field(default_factory=dict)


class HAOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": "Router lease and readiness state."}
    )

    ready: bool
    role: Literal["active", "standby", "fenced"]
    standby: bool
    epoch: int
    holder: str
    blocked: str


class DrainIn(BaseModel):
    model_config = ConfigDict(json_schema_extra={"description": "One lifecycle drain action."})

    engines: list[str] = Field(default_factory=list)
    wave: bool = False
    deadline_s: float = 300.0
    restart: bool = True


class SharedDeviceIn(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "A shared-device allocation as the fleet file holds it."},
    )

    group: str
    gpu_uuid: str
    device_allowance: float
    gpu_memory_utilization: float


class EngineSpecIn(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "One engine entry as the fleet file holds it."},
    )

    iid: str
    url: str
    role: Literal["prefill", "decode"] = "decode"
    pin: bool = False
    attestation_url: str = ""
    shared_device: SharedDeviceIn | None = None


class EngineSpecOut(BaseModel):
    model_config = ConfigDict(json_schema_extra={"description": "One member's engine entry."})

    iid: str
    url: str
    role: Literal["prefill", "decode"]
    pin: bool = False
    attestation_url: str = ""
    shared_device: SharedDeviceIn | None = None


class JoinOut(BaseModel):
    model_config = ConfigDict(json_schema_extra={"description": "The result of one join request."})

    iid: str
    joined: bool
    checks: list[str]
    failures: list[str]


class MembershipOut(BaseModel):
    model_config = ConfigDict(
        serialize_by_alias=True,
        json_schema_extra={"description": "The router's engine membership snapshot."},
    )

    schema_id: Literal["narwhal.membership"] = Field(alias="schema")
    schema_version: Literal[1]
    generation: int
    engines: list[EngineSpecOut]
    leaving: list[str]
    error: str = ""
    join: JoinOut | None = None


class ReadmitIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": "One lifecycle validation and readmission action."}
    )

    engines: list[str] = Field(default_factory=list)
    wave: bool = False


class LifecycleWaveOut(BaseModel):
    model_config = ConfigDict(json_schema_extra={"description": "Whole-wave lifecycle state."})

    id: str
    active: bool
    ready_to_stop: bool


class LifecycleRouterOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": "Router ownership and traffic readiness during lifecycle work."
        }
    )

    controls_fleet: bool
    ready: bool
    fleet_sha256: str = ""


class LifecycleEngineOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": "One engine's operator lifecycle state."}
    )

    state: str
    draining: bool
    accepts_new: bool
    ready_to_stop: bool
    resident: ResidentOut
    pending_handoffs: int = 0
    deadline_at: float | None
    restart_required: bool
    leaving: bool = False
    wave_id: str
    old_process_start: float | None
    new_process_start: float | None
    checks: list[str]
    error: str
    relaunch: bool = False


class LifecycleViewOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": "Lifecycle state embedded in the router state response."}
    )

    engine_restart_policy: Literal["individual", "whole_wave"] = "individual"
    process_starts: dict[str, float] = Field(default_factory=dict)

    router: LifecycleRouterOut
    wave: LifecycleWaveOut
    engines: dict[str, LifecycleEngineOut]
    events: list[dict[str, Any]]


class HealthEngineOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": "Drift-window evidence accounting for one engine."}
    )

    scored: int = 0
    undersampled: int = 0
    last_scored_s_ago: float | None = None
    prefill_paused: bool = False
    prefill_pauses: int = 0


class EngineStreaksOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": "One engine's consecutive breaker failure streaks, keyed by class."
        }
    )

    connection: int = 0
    timeout: int = 0
    overload: int = 0
    inference_status: int = 0
    kv_handoff: int = 0
    stream: int = 0
    liveness: int = 0


class VerifyingOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": "One engine with a breaker verification probe in flight."}
    )

    iid: str
    kind: str


class EjectionCountOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": "Ejections of one engine for one cause since process start."
        }
    )

    iid: str
    cause: str
    count: int


class HoldStartCountOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": "Holds of one kind started on one engine since process start."
        }
    )

    iid: str
    kind: Literal["timed", "inference"]
    count: int


class HoldEndCountOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "Holds of one kind on one engine that ended for one cause since process start."
            )
        }
    )

    iid: str
    kind: Literal["timed", "inference"]
    cause: str
    count: int


class ProbeCountOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "Verification probe outcomes for one engine and probe kind since process start."
            )
        }
    )

    iid: str
    kind: str
    outcome: str
    count: int


class ReadmissionCountOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "Returns of one ejected engine to placement by one recovery path "
                "since process start."
            )
        }
    )

    iid: str
    evidence: str
    count: int


class BreakerOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "Breaker failure accounting: per-class streaks, pending probes and "
                "transition counts.\n"
                "\n"
                "`liveness` streaks count health-sweep misses."
            )
        }
    )

    failures: dict[str, EngineStreaksOut] = Field(default_factory=dict)
    verifying: list[VerifyingOut] = Field(default_factory=list)
    ejections: list[EjectionCountOut] = Field(default_factory=list)
    hold_starts: list[HoldStartCountOut] = Field(default_factory=list)
    hold_ends: list[HoldEndCountOut] = Field(default_factory=list)
    probes: list[ProbeCountOut] = Field(default_factory=list)
    readmissions: list[ReadmissionCountOut] = Field(default_factory=list)


class TimedHoldOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": "One engine under a timed failure quarantine."}
    )

    iid: str
    held_s: float | None = None
    remaining_s: float


class InferenceHoldOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": "One engine held until an inference probe passes."}
    )

    iid: str
    held_s: float | None = None
    recorded_producers: list[str] = Field(default_factory=list)


class HoldsOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": "Current placement holds, split by kind."}
    )

    timed: list[TimedHoldOut] = Field(default_factory=list)
    inference: list[InferenceHoldOut] = Field(default_factory=list)


class ResidencyOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "One engine's prefix-residency synchronisation with its attestation sidecar."
            )
        }
    )

    known: bool
    reason: str
    epoch: str | None = None
    sequence: int | None = None
    block_size: int | None = None
    resident_blocks: dict[str, int] = Field(default_factory=dict)
    resyncs: int = 0


class PeerReleaseOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"description": "Release rounds for one ejected engine."}
    )

    rounds: int
    next_round_s: float | None


class FirstTokenCalibrationOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "First-token calibration verified at startup, labelled by each "
                "engine's process start."
            )
        }
    )

    status: Literal["measured", "reused", "uncalibrated"]
    captured_at_unix: float | None
    candidate_deadline_s: float | None
    engines: dict[str, Literal["measured", "reused"]]


class StateOut(BaseModel):
    model_config = ConfigDict(
        serialize_by_alias=True,
        json_schema_extra={"description": "Live router and scheduler state."},
    )

    schema_id: Literal["narwhal.state"] = Field(alias="schema")
    schema_version: Literal[1]
    journal_run: str = ""
    served: int
    slo_met: int = 0
    offered: int = 0
    unsized_offered: int = 0
    expired: int = 0
    failed: int
    cancelled: int = 0
    invalid_requests: int
    controller: str
    token_accounting: str
    control: ControlOut = Field(default_factory=lambda: ControlOut())
    monitoring: MonitoringOut = Field(default_factory=lambda: MonitoringOut())
    ha: HAOut
    lifecycle: LifecycleViewOut
    membership: MembershipStateOut = Field(default_factory=MembershipStateOut)
    admission: AdmissionOut
    outcome_reasons: dict[str, dict[str, int]] = Field(default_factory=dict)
    seats: SeatsOut = Field(default_factory=SeatsOut)
    handoff: dict[str, EngineHandoffOut] = Field(default_factory=dict)
    serving: ServingOut = Field(default_factory=ServingOut)
    http_pools: HttpPoolsOut
    pools: PoolsOut
    load: LoadOut
    thresholds: ThresholdsOut
    slo: SLOOut
    first_token_timeout_s: float
    first_token_calibration: FirstTokenCalibrationOut
    resident: dict[str, ResidentOut]
    pinned: list[str] = []
    min_prefill: int = 1
    min_decode: int = 1
    below_floor: BelowFloorOut
    ejected: list[str]
    peer_release: dict[str, PeerReleaseOut] = Field(default_factory=dict)
    draining: list[str] = []
    probation: list[str] = []
    health: dict[str, HealthEngineOut] = {}
    unserved: int
    panic_bypasses: int
    attainment: AttainmentOut = Field(default_factory=lambda: AttainmentOut())
    demand_history: dict[str, dict[str, int | float]] = Field(default_factory=dict)
    demand_evidence: DemandEvidenceOut = Field(default_factory=lambda: DemandEvidenceOut())
    flips_refused: list[FlipRefusedOut]
    flips: list[FlipOut]
    quarantined: list[str] = []
    holds: HoldsOut = Field(default_factory=HoldsOut)
    breaker: BreakerOut = Field(default_factory=BreakerOut)
    residency: dict[str, ResidencyOut] = Field(default_factory=dict)
    decode_floor: DecodeFloorOut
