"""Request and response models of the router HTTP API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class HealthOut(BaseModel):
    """Router state and engine counts."""

    status: str
    instances: int
    available_instances: int


class ModelOut(BaseModel):
    """The model served by the router."""

    id: str
    object: str
    owned_by: str


class ModelsOut(BaseModel):
    """List of the models served by the router."""

    object: str
    data: list[ModelOut]


class AdmissionOut(BaseModel):
    """Admission seats, queue depths, saturation and refusal counts."""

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
    """Count of failed attempts for one phase and reason."""

    phase: str
    reason: str
    count: int


class EngineSeatsOut(BaseModel):
    """Prefill and decode seat limits of one engine."""

    prefill: int = 0
    decode: int = 0
    sequence_limit: int | None = None


class SeatsOut(BaseModel):
    """Mean prompt length and seat limits of each engine."""

    mean_input_len: float | None = None
    engines: dict[str, EngineSeatsOut] = Field(default_factory=dict)


class EngineHandoffOut(BaseModel):
    """KV lease, renewal margin and handoff bound of one engine, in seconds."""

    kv_lease_s: int | None = None
    renewal_s: int | None = None
    bound_s: float | None = None


class ServingOut(BaseModel):
    """Requests held by the HTTP layer, attempt and retry counts, and token totals."""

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
    """Connection limits and pool timeout of the router's HTTP pools to the engines."""

    data_connections: int
    control_connections: int
    pool_timeout_s: float


class PoolsOut(BaseModel):
    """Engines in the prefill pool and in the decode pool."""

    prefill: list[str]
    decode: list[str]


class LoadOut(BaseModel):
    """Load of the prefill pool and of the decode pool."""

    prefill: float
    decode: float


class ThresholdsOut(BaseModel):
    """Role control thresholds from the configuration."""

    expand: float
    shrink: float
    cooldown_s: float
    sustained_intervals: int
    dwell_s: float
    panic_ratio: float


class SLOOut(BaseModel):
    """TTFT and TPOT targets and their origin."""

    ttft_s: float
    tpot_s: float
    origin: Literal["configured", "derived"] = "configured"


class ResidentOut(BaseModel):
    """Requests resident on an engine in each phase."""

    prefill: int
    decode: int


class FlipOut(BaseModel):
    """One role change of an engine."""

    at: float
    iid: str
    to: str
    by: str
    prefill_inflight: int
    decode_inflight: int
    drained_s: float | None


class FlipRefusedOut(BaseModel):
    """One role change that the scheduler refused."""

    at: float
    to: str
    why: str


class AttainmentOut(BaseModel):
    """Coverage of the retained SLO outcome history."""

    bucket_s: float = 0.0
    retained_s: float = 0.0
    covered_s: float = 0.0
    buckets: int = 0
    outcomes: int = 0
    pruned_buckets: int = 0
    pruned_outcomes: int = 0


class DemandEvidenceOut(BaseModel):
    """Demand evidence that gates a move of an engine from decode to prefill."""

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
    """Failure counts of one monitoring stage."""

    failures: int = 0
    consecutive: int = 0
    last_class: str | None = None
    last_at: float | None = None


class MonitoringOut(BaseModel):
    """Health of the monitoring loop, event loop load and failures of each stage."""

    degraded: bool = False
    reason: str | None = None
    core_consecutive: int = 0
    core_failures: int = 0
    event_loop_lag_s: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    event_loop_lag_high_water_s: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    event_loop_busy_s: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    stages: dict[str, MonitoringStageOut] = Field(default_factory=dict)


class DecodeFloorOut(BaseModel):
    """Decode engine minimum and the moves made to restore it."""

    min_decode: int = 1
    live_decode: int = 0
    below_floor: bool = False
    restoration_moves: int = 0


class ControllerDecisionOut(BaseModel):
    """One role controller decision with the measurements behind it."""

    model_config = ConfigDict(extra="forbid")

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
    """Role controller decision and role change counts, with the last decision."""

    advisory: bool = False
    last_decision: ControllerDecisionOut | None = None
    decisions: dict[str, int] = Field(default_factory=dict)
    flips: dict[str, int] = Field(default_factory=dict)
    flip_reversals: int = 0
    flips_refused: int = 0
    flip_inflight: dict[str, int] = Field(default_factory=dict)


class BelowFloorOut(BaseModel):
    """Breaches of the prefill engine minimum and the time spent below it."""

    active: bool
    live_prefill: int
    since: float | None = None
    breaches: int = 0
    cumulative_s: float = 0.0


class MembershipStateOut(BaseModel):
    """Membership generation and counts of join and leave outcomes."""

    generation: int = 0
    joins: dict[str, int] = Field(default_factory=dict)
    leaves: dict[str, int] = Field(default_factory=dict)


class HAOut(BaseModel):
    """Lease role, epoch and holder of the router."""

    ready: bool
    role: Literal["active", "standby", "fenced"]
    standby: bool
    epoch: int
    holder: str
    blocked: str


class DrainIn(BaseModel):
    """Engines to drain, as one engine or a whole wave."""

    engines: list[str] = Field(default_factory=list)
    wave: bool = False
    deadline_s: float = 300.0
    restart: bool = True


class SharedDeviceIn(BaseModel):
    """GPU share of an engine that runs on a shared device."""

    model_config = ConfigDict(extra="forbid")

    group: str
    gpu_uuid: str
    device_allowance: float
    gpu_memory_utilization: float


class EngineSpecIn(BaseModel):
    """Engine entry to add to the fleet."""

    model_config = ConfigDict(extra="forbid")

    iid: str
    url: str
    role: Literal["prefill", "decode"] = "decode"
    pin: bool = False
    attestation_url: str = ""
    shared_device: SharedDeviceIn | None = None


class EngineSpecOut(BaseModel):
    """Engine entry in the membership."""

    iid: str
    url: str
    role: Literal["prefill", "decode"]
    pin: bool = False
    attestation_url: str = ""
    shared_device: SharedDeviceIn | None = None


class JoinOut(BaseModel):
    """Result of a join request, with the checks passed and failed."""

    iid: str
    joined: bool
    checks: list[str]
    failures: list[str]


class MembershipOut(BaseModel):
    """Membership document: generation, engines and the result of the request."""

    model_config = ConfigDict(serialize_by_alias=True)

    schema_id: Literal["narwhal.membership"] = Field(alias="schema")
    schema_version: Literal[1]
    generation: int
    engines: list[EngineSpecOut]
    leaving: list[str]
    error: str = ""
    join: JoinOut | None = None


class ReadmitIn(BaseModel):
    """Engines to validate and readmit, as one engine or a whole wave."""

    engines: list[str] = Field(default_factory=list)
    wave: bool = False


class LifecycleWaveOut(BaseModel):
    """Active restart wave and whether its engines can stop."""

    id: str
    active: bool
    ready_to_stop: bool


class LifecycleRouterOut(BaseModel):
    """Whether the router controls the fleet and is ready."""

    controls_fleet: bool
    ready: bool
    fleet_sha256: str = ""


class LifecycleEngineOut(BaseModel):
    """Drain and readmission state of one engine."""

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
    """Lifecycle state of the router, the wave and every engine."""

    engine_restart_policy: Literal["individual", "whole_wave"] = "individual"
    process_starts: dict[str, float] = Field(default_factory=dict)

    router: LifecycleRouterOut
    wave: LifecycleWaveOut
    engines: dict[str, LifecycleEngineOut]
    events: list[dict[str, Any]]


class HealthEngineOut(BaseModel):
    """Decode drift window counts of one engine."""

    scored: int = 0
    undersampled: int = 0
    last_scored_s_ago: float | None = None
    prefill_paused: bool = False
    prefill_pauses: int = 0


class EngineStreaksOut(BaseModel):
    """Consecutive failures of one engine by failure class."""

    connection: int = 0
    timeout: int = 0
    overload: int = 0
    inference_status: int = 0
    kv_handoff: int = 0
    stream: int = 0
    liveness: int = 0


class VerifyingOut(BaseModel):
    """Verification in progress on one engine."""

    iid: str
    kind: str


class EjectionCountOut(BaseModel):
    """Count of ejections of one engine for one cause."""

    iid: str
    cause: str
    count: int


class HoldStartCountOut(BaseModel):
    """Count of placement holds started on one engine, by kind."""

    iid: str
    kind: Literal["timed", "inference"]
    count: int


class HoldEndCountOut(BaseModel):
    """Count of placement holds ended on one engine, by kind and cause."""

    iid: str
    kind: Literal["timed", "inference"]
    cause: str
    count: int


class ProbeCountOut(BaseModel):
    """Count of probes of one engine, by kind and outcome."""

    iid: str
    kind: str
    outcome: str
    count: int


class ReadmissionCountOut(BaseModel):
    """Count of readmissions of one engine, by evidence."""

    iid: str
    evidence: str
    count: int


class BreakerOut(BaseModel):
    """Failure streaks, verifications, holds, probes, ejections and readmissions of the engines."""

    failures: dict[str, EngineStreaksOut] = Field(default_factory=dict)
    verifying: list[VerifyingOut] = Field(default_factory=list)
    ejections: list[EjectionCountOut] = Field(default_factory=list)
    hold_starts: list[HoldStartCountOut] = Field(default_factory=list)
    hold_ends: list[HoldEndCountOut] = Field(default_factory=list)
    probes: list[ProbeCountOut] = Field(default_factory=list)
    readmissions: list[ReadmissionCountOut] = Field(default_factory=list)


class TimedHoldOut(BaseModel):
    """Timed placement hold on one engine."""

    iid: str
    held_s: float | None = None
    remaining_s: float


class InferenceHoldOut(BaseModel):
    """Placement hold on one engine until an inference probe passes."""

    iid: str
    held_s: float | None = None
    recorded_producers: list[str] = Field(default_factory=list)


class HoldsOut(BaseModel):
    """Placement holds in effect."""

    timed: list[TimedHoldOut] = Field(default_factory=list)
    inference: list[InferenceHoldOut] = Field(default_factory=list)


class ResidencyOut(BaseModel):
    """Router view of the prefix cache of one engine."""

    known: bool
    reason: str
    epoch: str | None = None
    sequence: int | None = None
    block_size: int | None = None
    resident_blocks: dict[str, int] = Field(default_factory=dict)
    resyncs: int = 0


class PeerReleaseOut(BaseModel):
    """Peer release rounds run for one engine and seconds to the next."""

    rounds: int
    next_round_s: float | None


class FirstTokenCalibrationOut(BaseModel):
    """First-token deadline calibration and its status on each engine."""

    status: Literal["measured", "reused", "uncalibrated"]
    captured_at_unix: float | None
    candidate_deadline_s: float | None
    engines: dict[str, Literal["measured", "reused"]]


class StateOut(BaseModel):
    """Live router and scheduler state."""

    model_config = ConfigDict(serialize_by_alias=True)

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
