"""Request and response models of the router HTTP API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class HealthOut(BaseModel):
    """Router state and engine counts."""

    status: str = Field(
        description="Router state, in order of precedence: `ok` when the router is ready, "
        "`fenced` when its lease role is `fenced`, `maintenance` during a whole-wave drain, "
        "recovery or restart, `standby` for a standby, else `degraded`"
    )
    instances: int = Field(description="Number of engines in the membership")
    available_instances: int = Field(description="Number of engines eligible for placement")


class ModelOut(BaseModel):
    """The model served by the router."""

    id: str = Field(description="Served model name, from the `model` key of the router fleet file")
    object: str = Field(description="Always `model`")
    owned_by: str = Field(description="Always `narwhal`")


class ModelsOut(BaseModel):
    """List that contains the model served by the router."""

    object: str = Field(description="Always `list`")
    data: list[ModelOut] = Field(description="List that contains the model served by the router")


class AdmissionOut(BaseModel):
    """Admission seats, queue depths, saturation and refusal counts."""

    inflight: int = Field(description="Number of requests with an admission seat")
    queued: int = Field(default=0, description="Number of requests in the admission queue")
    queue_capacity: int = Field(
        default=0,
        description="Maximum size of the admission queue, from `serving.queue_capacity`",
    )
    queue_high_water: int = Field(
        default=0, description="Highest recorded depth of the admission queue"
    )
    waiting_prefill: int = Field(
        default=0, description="Number of requests waiting for a prefill seat"
    )
    waiting_decode: int = Field(
        default=0, description="Number of requests waiting for a decode seat"
    )
    limit: int = Field(
        description="In-flight limit: `--max-concurrent` of `narwhal-serve`, else "
        "`serving.max_connections`"
    )
    loop_lag_s: float = Field(
        default=0.0,
        ge=0.0,
        allow_inf_nan=False,
        description="Event loop scheduling delay that the latest 50 ms probe measured, in seconds",
    )
    sizing_delay_s: float = Field(
        default=0.0,
        ge=0.0,
        allow_inf_nan=False,
        description="Median prompt sizing time over the last 2 seconds, in seconds. 0 with "
        "fewer than 8 samples",
    )
    saturation_threshold_s: float = Field(
        default=0.0,
        ge=0.0,
        allow_inf_nan=False,
        description="Loop lag or sizing delay in seconds at which ingress rejects new requests "
        "as saturated, a quarter of `slo.ttft_s`",
    )
    media_length_estimates: int = Field(
        default=0,
        ge=0,
        description="Media requests whose prompt length the router estimated after engine "
        "tokenization timed out (`engine.tokenize_timeout_s`) or failed with transient errors",
    )
    rejected: int = Field(
        description="Requests rejected with HTTP 429 at the in-flight limit or on saturation, "
        "or with HTTP 503 while the router was not ready. A response of 400 or above that ends a "
        "request before dispatch without an outcome, other than 400, 404, 413 and 422, counts "
        "under the reason `unclassified`. `standby_refusals` are not counted"
    )
    refused: int = Field(
        description="Number of requests refused by a projected TTFT or decode check of predictive "
        "admission"
    )
    standby_refusals: dict[str, int] = Field(
        default_factory=dict,
        description="Requests this router rejected as a standby while its primary was live, by "
        "reason. The client retries them at the primary",
    )
    engine_auth: str = Field(
        default="boundary",
        description="How the router authenticates to the engines: `engine-credential` when "
        "`engine.engine_api_key_env` is set, else `boundary`",
    )
    mode: str = Field(
        default="predictive",
        description="Admission mode, `serving.admission`: `predictive` or `open`",
    )
    margin: float = Field(
        default=0.0,
        description="Fraction of `slo.ttft_s` added to the TTFT budget, `serving.admission_margin`",
    )


class AttemptFailuresOut(BaseModel):
    """Count of failed attempts for one phase and reason."""

    phase: str = Field(
        description="Phase of the request when the attempt failed, such as `prefill` or `decode`"
    )
    reason: str = Field(description="Failure reason, such as `engine_timeout` or `handoff`")
    count: int = Field(description="Failed attempts with this phase and reason")


class EngineSeatsOut(BaseModel):
    """Prefill and decode seat limits of one engine."""

    prefill: int = Field(
        default=0,
        description="Prompts of the mean length that the engine prefills within `slo.ttft_s`, "
        "from its profile. 0 without a profile or a recent prompt",
    )
    decode: int = Field(
        default=0,
        description="Decode seat limit: the lower of the attested sequence limit and "
        "`decode_max_requests` of the profile. 0 without either",
    )
    sequence_limit: int | None = Field(
        default=None,
        description="Sequence limit from the attested launch settings of the engine. Null when "
        "the engine attests none",
    )


class SeatsOut(BaseModel):
    """Mean prompt length and seat limits of each engine."""

    mean_input_len: float | None = Field(
        default=None,
        description="Mean prompt length in tokens over the last `controller.reactive.window_s`,"
        " to one decimal. Null without a prompt in that time",
    )
    engines: dict[str, EngineSeatsOut] = Field(
        default_factory=dict, description="Seat limits of each engine, by engine ID"
    )


class EngineHandoffOut(BaseModel):
    """KV lease, renewal margin and handoff bound of one engine, in seconds."""

    kv_lease_s: int | None = Field(
        default=None,
        description="KV lease of the engine as a prefill engine, from its attested launch "
        "settings, in seconds. Null when the engine attests none",
    )
    renewal_s: int | None = Field(
        default=None,
        description="KV lease minus the handoff bound, in whole seconds. Null without a KV lease",
    )
    bound_s: float | None = Field(
        default=None,
        description="Handoff bound: seconds after the prefill leg ends within which the router "
        "must dispatch the decode leg. Null without a KV lease",
    )


class ServingOut(BaseModel):
    """Requests held by the HTTP layer, attempt and retry counts, and token totals."""

    http_retained: int = Field(
        default=0, description="Completion requests in the router, admitted or queued"
    )
    http_retained_limit: int = Field(
        default=0,
        description="Completion requests the ingress accepts at most: the in-flight limit plus "
        "`serving.queue_capacity`",
    )
    http_retained_high_water: int = Field(
        default=0, description="Maximum completion requests the router has retained at once"
    )
    prefill_attempts: int = Field(
        default=0,
        description="Attempts started, retries included. Each attempt starts with its prefill leg",
    )
    decode_attempts: int = Field(default=0, description="Decode legs started, retries included")
    retry_attempts: int = Field(
        default=0, description="Attempts after the first attempt of a request"
    )
    retry_credits: float = Field(
        default=0.0, description="Credits of the retry budget that are neither spent nor reserved"
    )
    retry_credits_spent: int = Field(
        default=0, description="Retry credits spent by retries that the router dispatched"
    )
    retry_denied: int = Field(
        default=0, description="Retries denied because the retry budget had no credit"
    )
    served_after_retry: int = Field(
        default=0, description="Requests completed by an attempt after the first"
    )
    attempt_failures: list[AttemptFailuresOut] = Field(
        default_factory=list, description="Failed attempts counted by phase and reason"
    )
    decode_tokens_observed: int = Field(
        default=0,
        description="Output tokens read from the decode streams of every attempt, failed "
        "attempts included",
    )
    output_tokens: int = Field(
        default=0,
        description="Output tokens of completed requests, counted from token IDs or taken from "
        "the usage the engine reports",
    )
    upstream_seconds: dict[str, float] = Field(
        default_factory=dict,
        description="Seconds spent in engine calls by phase, `prefill` and `decode`, with "
        "transfers and failed attempts included",
    )


class HttpPoolsOut(BaseModel):
    """Connection limits and pool timeout of the router's HTTP pools to the engines."""

    data_connections: int = Field(
        description="Most connections the router opens to each engine for request legs, "
        "`serving.max_connections`"
    )
    control_connections: int = Field(
        description="Most connections the router opens for engine control calls, across all "
        "engines: `engine.control_connections`, or twice the engine count and at "
        "least 4 when that is 0"
    )
    pool_timeout_s: float = Field(
        description="Seconds a call waits for a free connection to an engine, "
        "`engine.pool_timeout_s`"
    )


class PoolsOut(BaseModel):
    """Engines in the prefill pool and in the decode pool."""

    prefill: list[str] = Field(description="Engines in the prefill role, available or not, sorted")
    decode: list[str] = Field(description="Engines in the decode role, available or not, sorted")


class LoadOut(BaseModel):
    """Load of the prefill pool and of the decode pool."""

    prefill: float = Field(
        description="Mean prefill load of the available engines that do prefill work, as a "
        "fraction of `slo.ttft_s`"
    )
    decode: float = Field(
        description="Mean decode load of the available engines in the decode role. An "
        "engine's load is its observed token interval minus its idle interval, over "
        "`slo.tpot_s` minus the idle interval. The idle interval is that of the profile at no "
        "load times the engine's decode correction. Without a profile, or when the idle "
        "interval reaches `slo.tpot_s`, the load is the observed interval over `slo.tpot_s`"
    )


class ThresholdsOut(BaseModel):
    """Role control thresholds from the configuration."""

    expand: float = Field(
        description="Pressure threshold for expanding a role pool, `controller.thresholds.expand`"
    )
    shrink: float = Field(
        description="Pressure threshold for shrinking a role pool, `controller.thresholds.shrink`"
    )
    cooldown_s: float = Field(
        description="Seconds after the router starts and after each move to decode during which"
        " a reactive move to decode is blocked, `controller.thresholds.cooldown_s`. A move that "
        "restores `min_decode` skips it, and `panic_ratio` can lift it"
    )
    sustained_intervals: int = Field(
        description="Consecutive evaluations that a regular move needs, unless "
        "`controller.reactive.confirmations` is larger, "
        "`controller.thresholds.sustained_intervals`. Urgent recoveries need one, as do a "
        "`settled_departure` move from a role at most `shrink` "
        "and a `source_shrink` move with complete demand from a role at most `shrink` to a "
        "role at `expand` or above. The controller also makes a later departure move after "
        "one evaluation from one confirmation period plus `controller.reactive.step_s` in, "
        "when it scores the split past the move's target at least "
        "`controller.reactive.movement_margin` lower on recent demand alone and the losing "
        "role there is at most `expand`. `sustained_intervals` is also the length of the "
        "panic streak, in controller calls"
    )
    dwell_s: float = Field(
        description="Seconds an engine keeps its role after a change or a join, "
        "`controller.thresholds.dwell_s`. A move that restores `min_prefill` skips it"
    )
    panic_ratio: float = Field(
        description="Multiple of `expand` that decode load must reach, with prefill load at "
        "most `shrink`, for `sustained_intervals` consecutive controller calls before a move to "
        "decode skips the cooldown, `controller.thresholds.panic_ratio`. 0 turns the bypass off"
    )


class SLOOut(BaseModel):
    """TTFT and TPOT targets and their origin."""

    ttft_s: float = Field(description="TTFT target in seconds, `slo.ttft_s`")
    tpot_s: float = Field(description="TPOT target in seconds, `slo.tpot_s`")
    origin: Literal["configured", "derived"] = Field(
        default="configured",
        description="Where the targets come from: `configured` by the operator, or `derived` by"
        " `fleet-limits` from the profiles and calibration",
    )


class ResidentOut(BaseModel):
    """Requests resident on an engine in each phase."""

    prefill: int = Field(description="Prefill legs resident on the engine")
    decode: int = Field(description="Decode legs resident on the engine")


class FlipOut(BaseModel):
    """One role change of an engine."""

    at: float = Field(description="Router monotonic clock reading at the role change, in seconds")
    iid: str = Field(description="Engine ID")
    to: str = Field(description="New role: `prefill` or `decode`")
    by: str = Field(description="Caller: `reactive`, `decode_floor`, `floor_recovery` or `opening`")
    prefill_inflight: int = Field(description="Prefill requests on the engine at the change")
    decode_inflight: int = Field(description="Decode requests on the engine at the change")
    drained_s: float | None = Field(
        description="Seconds until the work of the old role on the engine finished. Null until "
        "it does"
    )


class FlipRefusedOut(BaseModel):
    """One role change that the scheduler refused."""

    at: float = Field(description="Router monotonic clock reading at the refusal, in seconds")
    to: str = Field(description="Role of the refused move: `prefill` or `decode`")
    why: str = Field(description="Guard that blocked the move, or `advisory mode`")


class AttainmentOut(BaseModel):
    """Coverage of the retained SLO outcome history."""

    bucket_s: float = Field(
        default=0.0,
        description="Width of one bucket of the outcome history, "
        "`controller.monitor_interval_s` seconds",
    )
    retained_s: float = Field(
        default=0.0,
        description="Seconds of outcome history kept, four times `controller.reactive.window_s`",
    )
    covered_s: float = Field(
        default=0.0,
        description="Seconds from the start of the oldest retained bucket to now, at most "
        "`retained_s`",
    )
    buckets: int = Field(default=0, description="Retained buckets")
    outcomes: int = Field(
        default=0,
        description="Retained outcomes: requests that ended other than `cancelled`, `rejected` "
        "or `invalid`, each with whether it met each target",
    )
    pruned_buckets: int = Field(
        default=0,
        description="Buckets dropped once more than `retained_s` older than the newest bucket. "
        "The router prunes only when an outcome opens a new bucket",
    )
    pruned_outcomes: int = Field(default=0, description="Outcomes in the dropped buckets")


class DemandEvidenceOut(BaseModel):
    """Demand evidence that gates a move of an engine from decode to prefill."""

    span_s: float = Field(
        default=0.0, description="Seconds from the oldest arrival counted in the evidence to now"
    )
    arrivals: int = Field(
        default=0,
        description="Sized arrivals since the latest restart event, over at most `max_span_s`",
    )
    required_span_s: float = Field(
        default=0.0,
        description="Span that closes the evidence with enough arrivals, "
        "`controller.reactive.evidence_span_s`",
    )
    required_arrivals: int = Field(
        default=0,
        description="Arrivals that close the evidence over `required_span_s`, "
        "`controller.reactive.evidence_min_arrivals`",
    )
    max_span_s: float = Field(
        default=0.0,
        description="Longest span the evidence covers, `controller.reactive.evidence_max_span_s`",
    )
    closed: bool = Field(default=False, description="Whether the evidence is closed")
    risk_kind: str | None = Field(
        default=None,
        description="Latest restart event: `first_token_timeout` when a decode leg misses its "
        "calibrated first-token limit, or `p_to_d_recovery` when an engine moves to decode. "
        "Null before the first event",
    )
    risk_age_s: float | None = Field(
        default=None, description="Seconds since the latest restart event. Null before the first"
    )
    risk_events: dict[str, int] = Field(
        default_factory=dict,
        description="Restart events counted by kind: `first_token_timeout` and `p_to_d_recovery`",
    )
    short_decode_engines: float | None = Field(
        default=None,
        description="Decode work over the last `required_span_s`, in engines. Null when it is "
        "infinite",
    )
    long_decode_engines: float | None = Field(
        default=None,
        description="Decode work of the latest window estimate, in engines. Null when it is "
        "infinite",
    )
    trend_ratio: float | None = Field(
        default=None,
        description="`short_decode_engines` divided by `long_decode_engines`. Null while the "
        "long estimate is 0 or when the ratio is not finite",
    )
    envelope_decode_engines: float | None = Field(
        default=None,
        description="Larger of the short and long decode estimates, which scores a move to "
        "prefill, in engines. Null when it is infinite",
    )
    blocked_gate: str = Field(
        default="none",
        description="Gate that blocks a move to prefill: `evidence`, `risk`, `trend`, or `none`",
    )


class MonitoringStageOut(BaseModel):
    """Failure counts of one monitoring stage."""

    failures: int = Field(default=0, description="Failures of the stage")
    consecutive: int = Field(
        default=0, description="Consecutive failures of the stage. A pass of the stage resets it"
    )
    last_class: str | None = Field(
        default=None, description="Exception class of the latest failure. Null before the first"
    )
    last_at: float | None = Field(
        default=None,
        description="Router monotonic clock reading at the latest failure, in seconds. Null "
        "before the first",
    )


class MonitoringOut(BaseModel):
    """Health of the monitoring loop, event loop load and failures of each stage."""

    degraded: bool = Field(
        default=False,
        description="Whether `controller.monitor_failure_limit` consecutive failed monitoring "
        "passes have degraded monitoring. A degraded router is not ready",
    )
    reason: str | None = Field(
        default=None,
        description="First failure of the run of passes that degraded monitoring, as "
        "`<exception class>:<stage>`. Null while monitoring is healthy",
    )
    core_consecutive: int = Field(
        default=0, description="Consecutive monitoring passes with a failed stage"
    )
    core_failures: int = Field(default=0, description="Monitoring passes with a failed stage")
    event_loop_lag_s: float = Field(
        default=0.0,
        ge=0.0,
        allow_inf_nan=False,
        description="How late the latest monitoring pass started, in seconds",
    )
    event_loop_lag_high_water_s: float = Field(
        default=0.0, ge=0.0, allow_inf_nan=False, description="Largest `event_loop_lag_s` so far"
    )
    event_loop_busy_s: float = Field(
        default=0.0,
        ge=0.0,
        allow_inf_nan=False,
        description="CPU seconds the event loop thread has used since the monitoring loop started",
    )
    stages: dict[str, MonitoringStageOut] = Field(
        default_factory=dict,
        description="Failure counts of each stage of the monitoring pass, by stage name",
    )


class DecodeFloorOut(BaseModel):
    """Decode engine minimum and the moves made to restore it."""

    min_decode: int = Field(
        default=1,
        description=(
            "Minimum number of decode engines available for placement, `controller.min_decode`"
        ),
    )
    live_decode: int = Field(default=0, description="Decode engines available for placement")
    below_floor: bool = Field(
        default=False, description="Whether `live_decode` is below `min_decode`"
    )
    restoration_moves: int = Field(
        default=0, description="Prefill engines moved to decode to restore `min_decode`"
    )


class ControllerDecisionOut(BaseModel):
    """One role controller decision with the measurements behind it."""

    model_config = ConfigDict(extra="forbid")

    at: float = Field(description="Router monotonic clock reading at the decision, in seconds")
    prefill: int = Field(
        description="Prefill engines of the split that the decision proposes. A hold reports "
        "the best-scoring adjacent split, or the current count when it scored none. An urgent "
        "evaluation held before scoring reports the current count plus or minus 1"
    )
    decode: int = Field(
        description="Decode engines of the split that the decision proposes. A hold reports "
        "the best-scoring adjacent split, or the current count when it scored none. An urgent "
        "evaluation held before scoring reports the current count plus or minus 1"
    )
    by: str = Field(
        description="Caller: `reactive` for an evaluation, `decode_floor` or `floor_recovery` "
        "for a role floor restoration, `opening` for the opening split"
    )
    reason: str = Field(
        description="Reason the controller moved, held or blocked, such as `waiting for sustained "
        "demand`"
    )
    result: str = Field(description="`applied`, `held`, `blocked` or `advisory`")
    applied: bool = Field(description="Whether `result` is `applied`, so an engine changed role")
    current_prefill: int | None = Field(
        default=None,
        description="Prefill engines of the current split. Null in a role floor restoration, "
        "and in a regular evaluation held before scoring splits",
    )
    current_decode: int | None = Field(
        default=None,
        description="Decode engines of the current split. Null in a role floor restoration, and"
        " in a regular evaluation held before scoring splits",
    )
    prefill_work: float | None = Field(
        default=None,
        description="Prefill work of the scored demand, in engines. Null in a role floor "
        "restoration and while fleet health is changing",
    )
    decode_work: float | None = Field(
        default=None,
        description="Decode work of the scored demand, in engines. Null in a role floor "
        "restoration and while fleet health is changing",
    )
    projected_ttft_ratio: float | None = Field(
        default=None,
        description="TTFT ratio of the proposed split. Null when the decision scored no split "
        "or the ratio is infinite",
    )
    projected_tpot_ratio: float | None = Field(
        default=None,
        description="TPOT ratio of the proposed split. Null when the decision scored no split "
        "or the ratio is infinite",
    )
    projected_decode_wait_ratio: float | None = Field(
        default=None,
        description="Decode wait ratio of the proposed split. Null when the decision scored no "
        "split",
    )
    objective: float | None = Field(
        default=None,
        description="Objective of the proposed split, the worst of its three ratios. Null when "
        "the decision scored no split or it is infinite",
    )
    objective_delta: float | None = Field(
        default=None,
        description="Objective of the current split minus that of the proposed split; positive "
        "is an improvement. Null when no split was scored or it is not finite",
    )
    decode_tokens_per_engine: float | None = Field(
        default=None,
        description="Resident decode tokens divided by the larger of the decode engines of the "
        "proposed split and the engines with resident decode legs, or the current decode "
        "engines when no engine has any. Null when the decision scored no split",
    )
    decode_slo_capacity_tokens: float | None = Field(
        default=None,
        description="Decode tokens per engine that the profiles of the available engines keep "
        "within `slo.tpot_s` at the split, averaged over the profiles. Null without a scored "
        "split, or when an available engine has no profile",
    )
    decode_kv_capacity_tokens: float | None = Field(
        default=None,
        description="Smallest KV capacity among the profiles of the available engines at the "
        "split, in tokens. Null without a scored split, when an available engine has no "
        "profile, or when a profile has no KV capacity",
    )
    decode_request_limit: int | None = Field(
        default=None,
        description="Smallest, over the profiles of the available engines at the split, of the"
        " most concurrent decode requests that each profile covers at the mean resident tokens "
        "per decode request. Null without a scored split or resident decode requests, or when "
        "an available engine has no profile",
    )
    decode_requests_per_engine: float | None = Field(
        default=None,
        description="Resident decode requests divided by the larger of the decode engines of "
        "the proposed split and the engines with resident decode legs, or the current decode "
        "engines when no engine has any. Null when the decision scored no split",
    )
    pending_decode_requests: int | None = Field(
        default=None,
        description="Requests in prefill or waiting for admission or placement, which decode "
        "has yet to serve. Null when the decision scored no split",
    )
    pending_decode_tokens: float | None = Field(
        default=None,
        description="Prompt tokens plus half the expected output tokens of the pending decode "
        "requests. Null when the decision scored no split",
    )
    decode_profile_covered: bool | None = Field(
        default=None,
        description="Whether the decode profiles of the proposed split cover its decode work. "
        "Null when the decision scored no split",
    )
    decode_correction: float | None = Field(
        default=None,
        description="Median decode correction of the decode engines. 1.0 without a decode "
        "engine. Null when the decision scored no split",
    )
    arrivals: int | None = Field(
        default=None,
        description="Arrivals, sized and unsized, in the scored demand. Null in a role floor "
        "restoration and while fleet health is changing",
    )
    output_observations: int | None = Field(
        default=None,
        description="Completed requests in the output history, which covers four times "
        "`controller.reactive.window_s`. Null in a role floor restoration and while"
        " fleet health is changing",
    )
    demand_complete: bool | None = Field(
        default=None,
        description="Whether the demand is complete; with incomplete demand the controller acts"
        " only on observed load. Null in a role floor restoration and while fleet "
        "health is changing",
    )
    arrivals_beyond_profile: int | None = Field(
        default=None,
        description="Arrivals longer than the measured prefill lengths of at least one profile."
        " Null in a role floor restoration and while fleet health is changing",
    )
    unsized_offers: int | None = Field(
        default=None,
        description="Arrivals in the window that the router could not size, including those "
        "still pending. Null in a role floor restoration and while fleet health is "
        "changing",
    )
    decision_basis: str | None = Field(
        default=None,
        description="`demand_projection`, `prefill_pressure_recovery`, "
        "`decode_pressure_recovery`, `projected_ttft_recovery` or "
        "`early_decode_recovery`. Null in a role floor restoration, and in a "
        "regular evaluation held before scoring splits",
    )
    observed_prefill_ratio: float | None = Field(
        default=None,
        description="Observed prefill load, as a fraction of `slo.ttft_s`. Null in a role floor"
        " restoration and while fleet health is changing",
    )
    recovery_prefill_ratio: float | None = Field(
        default=None,
        description="Observed prefill load, raised while requests wait for prefill to the "
        "resident and queued prefill seconds over prefill engines times `slo.ttft_s`. Null in a"
        " role floor restoration and while fleet health is changing",
    )
    observed_decode_ratio: float | None = Field(
        default=None,
        description="Observed decode load, computed as `load.decode` of the state document. "
        "Null in a role floor restoration and while fleet health is changing",
    )
    recovery_decode_ratio: float | None = Field(
        default=None,
        description="Decode load that incomplete demand acts on, equal to "
        "`observed_decode_ratio`. Null in a role floor restoration and while fleet "
        "health is changing",
    )
    eligibility_rule: str | None = Field(
        default=None,
        description="`projected_ttft_recovery`, `early_decode_recovery`, `mixed_pressure`, "
        "`settled_departure`, `steady_demand` or `source_shrink`. Null in a role "
        "floor restoration, and in a regular evaluation held before scoring splits",
    )
    demand_horizon_s: float | None = Field(
        default=None,
        description="Seconds of demand that the proposed split was scored on: the confirmation "
        "period for a departure move, otherwise `controller.reactive.window_s`. "
        "Null when no split was scored",
    )
    steady_horizon_s: float | None = Field(
        default=None,
        description="Confirmation period in seconds. Null when the decision scored no split",
    )
    steady_prefill_work: float | None = Field(
        default=None,
        description="Prefill work over the confirmation period, in engines. Null when no split "
        "was scored, in an urgent evaluation, or with incomplete demand",
    )
    steady_decode_work: float | None = Field(
        default=None,
        description="Decode work over the confirmation period, in engines. Null when no split "
        "was scored, in an urgent evaluation, or with incomplete demand",
    )
    steady_demand_s: float | None = Field(
        default=None,
        description="Seconds that demand over the confirmation period has matched the window "
        "demand. Null when they differ, with incomplete demand, in an urgent evaluation, or "
        "without a scored split",
    )
    departure_age_s: float | None = Field(
        default=None,
        description="Seconds since the departure started. Null without a departure in progress"
        " or a scored split",
    )
    departure_reverses: bool | None = Field(
        default=None,
        description="Whether, when the departure started, it opposed every reactive move of the"
        " last `window_s + evidence_span_s` and the latest of them was at least "
        "`evidence_span_s` old. Null without a departure in progress or a scored split",
    )
    confirmations: int | None = Field(
        default=None,
        description="Consecutive evaluations that proposed this move. A decode slot wait recovery, "
        "and an approved move to decode that waited for its engine to drain, report "
        "`required_confirmations`. Null unless the decision admitted a move",
    )
    required_confirmations: int | None = Field(
        default=None,
        description="Consecutive evaluations that the move needs before it is made. Null unless "
        "the decision admitted a move",
    )
    trigger_rid: str | None = Field(
        default=None,
        description="Request ID of the waiting request with the highest projected TTFT. Null "
        "outside an urgent evaluation on projected TTFT",
    )
    projected_ttft_s: float | None = Field(
        default=None,
        description="Projected TTFT of that request in seconds, including its wait so far. Null"
        " outside an urgent evaluation on projected TTFT",
    )
    ttft_slo_s: float | None = Field(
        default=None,
        description="TTFT target in seconds, `slo.ttft_s`. Null outside an urgent evaluation on"
        " projected TTFT",
    )
    trigger_projected_ttft_ratio: float | None = Field(
        default=None,
        description="`projected_ttft_s` divided by `ttft_slo_s`. Null outside an urgent "
        "evaluation on projected TTFT",
    )
    resident_prefill_s: float | None = Field(
        default=None,
        description=(
            "Predicted time in seconds to prefill the prompts already on the prefill engines. "
            "For each engine, the estimate includes the largest fixed prefill cost among its "
            "resident prompts once. Null outside an urgent evaluation based on projected TTFT"
        ),
    )
    queued_prefill_s: float | None = Field(
        default=None,
        description=(
            "Estimated prefill time for queued requests, in seconds. The estimate assumes "
            "that each request runs on the prefill engine that can complete it earliest. "
            "For each engine, the estimate includes only the largest curve constant among "
            "the requests assigned to it. The value is null if the decision includes "
            "neither scored demand nor a TTFT projection"
        ),
    )
    waiting_prefill: int | None = Field(
        default=None,
        description="Requests waiting for prefill. Null outside an urgent evaluation on "
        "projected TTFT",
    )
    initial_projected_ttft_s: float | None = Field(
        default=None,
        description="Highest projected TTFT, in seconds, among the signals that armed the "
        "urgent evaluation. Null outside an urgent evaluation on projected TTFT",
    )
    urgent_signals: int | None = Field(
        default=None,
        description="Signals that armed the urgent evaluation: arrivals projected to miss "
        "`slo.ttft_s`, or `slot_wait` refusals. Null outside an urgent evaluation",
    )
    event_to_evaluation_s: float | None = Field(
        default=None,
        description="Seconds from the first of those signals to the evaluation. Null outside an"
        " urgent evaluation",
    )
    candidate_projected_ttft_s: float | None = Field(
        default=None,
        description="Projected TTFT in seconds with one decode engine moved to prefill, for the"
        " engine that projects highest. Null unless a TTFT recovery scored the move",
    )
    candidate_projected_ttft_ratio: float | None = Field(
        default=None,
        description="`candidate_projected_ttft_s` divided by `slo.ttft_s`. Null unless a TTFT "
        "recovery scored the move",
    )
    projected_ttft_improvement_s: float | None = Field(
        default=None,
        description="`projected_ttft_s` minus `candidate_projected_ttft_s`. Null unless a TTFT "
        "recovery scored the move",
    )
    current_decode_ratio: float | None = Field(
        default=None,
        description="Worse of the TPOT ratio and the decode wait ratio of the current split. "
        "Null unless a decode slot wait recovery scored the move",
    )
    candidate_decode_ratio: float | None = Field(
        default=None,
        description="Worse of the TPOT ratio and the decode wait ratio of the proposed split. "
        "Null unless a decode slot wait recovery scored the move",
    )
    projected_decode_improvement: float | None = Field(
        default=None,
        description="`current_decode_ratio` minus `candidate_decode_ratio`. Null unless a "
        "decode slot wait recovery scored the move",
    )
    decode_capacity_safe: bool | None = Field(
        default=None,
        description="Whether the decode tokens per engine fit the KV capacity of the profiles. "
        "True for a move to decode and when no KV capacity is known. Null when no split was "
        "scored",
    )
    role_floors_safe: bool | None = Field(
        default=None,
        description="Whether the proposed split keeps `controller.min_prefill` and "
        "`controller.min_decode`. Null when the decision scored no split",
    )
    source_pressure_safe: bool | None = Field(
        default=None,
        description="Whether the role that loses the engine stays within its pressure limit. "
        "Null when the decision scored no split",
    )
    evidence_span_s: float | None = Field(
        default=None,
        description="`span_s` of the demand evidence. Null unless the decision scored a move to"
        " prefill",
    )
    evidence_arrivals: int | None = Field(
        default=None,
        description="`arrivals` of the demand evidence. Null unless the decision scored a move "
        "to prefill",
    )
    evidence_required_span_s: float | None = Field(
        default=None,
        description="`required_span_s` of the demand evidence. Null unless the decision scored "
        "a move to prefill",
    )
    evidence_required_arrivals: int | None = Field(
        default=None,
        description="`required_arrivals` of the demand evidence. Null unless the decision "
        "scored a move to prefill",
    )
    evidence_max_span_s: float | None = Field(
        default=None,
        description="`max_span_s` of the demand evidence. Null unless the decision scored a "
        "move to prefill",
    )
    evidence_closed: bool | None = Field(
        default=None,
        description="`closed` of the demand evidence. Null unless the decision scored a move to"
        " prefill",
    )
    risk_kind: str | None = Field(
        default=None,
        description="`risk_kind` of the demand evidence. Null unless the decision scored a move"
        " to prefill after a restart event",
    )
    risk_age_s: float | None = Field(
        default=None,
        description="`risk_age_s` of the demand evidence. Null unless the decision scored a "
        "move to prefill after a restart event",
    )
    evidence_short_decode_engines: float | None = Field(
        default=None,
        description="`short_decode_engines` of the demand evidence. Null unless the decision "
        "scored a move to prefill",
    )
    evidence_long_decode_engines: float | None = Field(
        default=None,
        description="`long_decode_engines` of the demand evidence. Null unless the decision "
        "scored a move to prefill",
    )
    evidence_trend_ratio: float | None = Field(
        default=None,
        description="`trend_ratio` of the demand evidence. Null unless the decision scored a "
        "move to prefill with a long estimate above 0",
    )
    evidence_envelope_decode_engines: float | None = Field(
        default=None,
        description="`envelope_decode_engines` of the demand evidence. Null unless the decision"
        " scored a move to prefill",
    )
    evidence_blocked_gate: str | None = Field(
        default=None,
        description="`blocked_gate` of the demand evidence. Null unless the decision scored a "
        "move to prefill",
    )


class ControlOut(BaseModel):
    """Role controller decision and role change counts, with the last decision."""

    advisory: bool = Field(
        default=False,
        description="Whether `controller.advisory` is set, so decisions record `advisory` and "
        "change no role",
    )
    last_decision: ControllerDecisionOut | None = Field(
        default=None, description="Latest decision of the role controller. Null before the first"
    )
    decisions: dict[str, int] = Field(
        default_factory=dict,
        description="Decisions counted by `<by>:<result>`, such as `reactive:held`",
    )
    flips: dict[str, int] = Field(
        default_factory=dict,
        description="Role changes counted by `<by>:<new role>`, such as `reactive:decode`",
    )
    flip_reversals: int = Field(
        default=0,
        description="Role changes that moved an engine back to the role it left in its previous"
        " change",
    )
    flips_refused: int = Field(
        default=0, description="Moves that a guard blocked or advisory mode withheld"
    )
    flip_inflight: dict[str, int] = Field(
        default_factory=dict,
        description="Requests resident on engines when they changed role, by phase: `prefill` "
        "and `decode`",
    )


class BelowFloorOut(BaseModel):
    """Breaches of the prefill engine minimum and the time spent below it."""

    active: bool = Field(
        description="Whether a breach of `controller.min_prefill` is in progress. A breach "
        "starts only after the available prefill engines have met the minimum"
    )
    live_prefill: int = Field(description="Prefill engines available for placement")
    since: float | None = Field(
        default=None,
        description="Router monotonic clock reading at the start of the breach, in seconds. "
        "Null without one",
    )
    breaches: int = Field(
        default=0,
        description="Times the available prefill engines fell below `controller.min_prefill` "
        "after meeting it",
    )
    cumulative_s: float = Field(
        default=0.0,
        description="Seconds spent below `controller.min_prefill` after first meeting it, "
        "including the breach in progress",
    )


class MembershipStateOut(BaseModel):
    """Membership generation and counts of join and leave outcomes."""

    generation: int = Field(
        default=0,
        description="Membership generation. It starts at 0, each join or leave adds 1, and the "
        "state handoff carries it to the next router",
    )
    joins: dict[str, int] = Field(
        default_factory=dict,
        description="Join requests that this router process handled, counted by outcome: "
        "`joined` or `refused`",
    )
    leaves: dict[str, int] = Field(
        default_factory=dict,
        description="Leave requests that this router process handled, counted by outcome: "
        "`left`, `refused` or `cancelled`",
    )
    builds: dict[str, Literal["current", "next"]] = Field(
        default_factory=dict,
        description="Engine build that each member last attested, by engine ID: `current` or "
        "`next`",
    )


class HAOut(BaseModel):
    """Lease role, epoch and holder of the router."""

    ready: bool = Field(
        description="Whether the router controls the fleet with healthy monitoring, has "
        "verified the engine processes against `engine_contract` when the fleet file sets one, "
        "is not held by a whole wave and has an engine available for placement"
    )
    role: Literal["active", "standby", "fenced"] = Field(
        description="Lease role: `fenced` while `blocked` is set or the lease has lapsed, else "
        "`standby` or `active`"
    )
    standby: bool = Field(
        description="Whether the router runs as a standby. Also true after a failed lease claim"
        " at start, a failed lease renewal and during shutdown. A lease that lapses before a "
        "renewal fails leaves it false, with `role` `fenced`"
    )
    epoch: int = Field(
        description="Epoch of the lease that the router last held. 0 when it has held none"
    )
    holder: str = Field(
        description="Holder name of the lease that the router last held. Empty when it has held"
        " none"
    )
    blocked: str = Field(
        description="Reason the router cannot acquire or retain control of the fleet, such as "
        "`lease renewal failed`, `lease held by another router`, `lease unavailable: <error>` or "
        "`shutting down`. Empty when no such condition exists"
    )


class DrainIn(BaseModel):
    """Engines to drain, as one engine or a whole-wave drain."""

    engines: list[str] = Field(
        default_factory=list,
        description="Engines to drain, by engine ID",
    )
    wave: bool = Field(
        default=False,
        description="Whether to drain every engine of the membership as a whole-wave drain",
    )
    deadline_s: float = Field(
        default=300.0,
        description="Seconds the drain may take before the engine is past its deadline. It "
        "must be above 0",
    )
    restart: bool = Field(
        default=True,
        description="Whether readmission requires an engine process that started after the drain",
    )


class SharedDeviceIn(BaseModel):
    """GPU share of an engine that runs on a shared device."""

    model_config = ConfigDict(extra="forbid")

    group: str = Field(description="Name of the group of engines that share the GPU")
    gpu_uuid: str = Field(description="UUID of the shared GPU")
    device_allowance: float = Field(
        description="Fraction of the GPU's memory that the group may take, above 0 and at most 1"
    )
    gpu_memory_utilization: float = Field(
        description="Fraction of the GPU's memory that this engine takes, above 0 and at most 1"
    )


class EngineSpecIn(BaseModel):
    """Engine entry to add to the fleet."""

    model_config = ConfigDict(extra="forbid")

    iid: str = Field(description="Engine ID, unique in the fleet")
    url: str = Field(description="Base URL of the engine's OpenAI-compatible server")
    role: Literal["prefill", "decode"] = Field(
        default="decode", description="Initial role of the engine"
    )
    pin: bool = Field(default=False, description="Whether the engine keeps its initial role")
    attestation_url: str = Field(
        default="",
        description="Attestation endpoint of the engine's sidecar. A join requires it",
    )
    shared_device: SharedDeviceIn | None = Field(
        default=None,
        description="Share of one GPU that the engine uses in a group of engines on that GPU. "
        "The router refuses a join that sets it",
    )


class PairPrefillIn(EngineSpecIn):
    """Engine entry of the prefill engine of a pair join."""

    role: Literal["prefill", "decode"] = Field(
        default="prefill", description="Role of the engine. The router accepts only `prefill`"
    )


class PairDecodeIn(EngineSpecIn):
    """Engine entry of the decode engine of a pair join."""

    role: Literal["prefill", "decode"] = Field(
        default="decode", description="Role of the engine. The router accepts only `decode`"
    )


class EnginePairIn(BaseModel):
    """Prefill and decode engines of the next engine build that join as a pair."""

    model_config = ConfigDict(extra="forbid")

    prefill: PairPrefillIn = Field(
        description="Engine entry of the prefill engine. The router sets its `role` to `prefill`"
    )
    decode: PairDecodeIn = Field(
        description="Engine entry of the decode engine. The router sets its `role` to `decode`"
    )


class EngineSpecOut(BaseModel):
    """Engine entry in the membership."""

    iid: str = Field(description="Engine ID")
    url: str = Field(description="Base URL of the engine's OpenAI-compatible server")
    role: Literal["prefill", "decode"] = Field(
        description="Initial role of the engine. `pools` in `GET /narwhal/state` has its "
        "current role"
    )
    pin: bool = Field(default=False, description="Whether the engine keeps its initial role")
    attestation_url: str = Field(
        default="",
        description="Attestation endpoint of the engine's sidecar. Empty when the engine has none",
    )
    shared_device: SharedDeviceIn | None = Field(
        default=None,
        description="Share of one GPU that the engine uses in a group of engines on that GPU. "
        "Null when it has a GPU of its own",
    )


class JoinOut(BaseModel):
    """Result of a join request, with the checks passed and failed."""

    iid: str = Field(description="Engine ID of the candidate")
    joined: bool = Field(description="Whether the candidate joined the membership")
    checks: list[str] = Field(description="Checks that the candidate passed")
    failures: list[str] = Field(
        description="Checks that the candidate failed. Empty when the router refused the entry "
        "before validation, with the reason in `error`"
    )


class MembershipOut(BaseModel):
    """Membership document: generation, engines and the result of the request."""

    model_config = ConfigDict(serialize_by_alias=True)

    schema_id: Literal["narwhal.membership"] = Field(
        alias="schema", description="Contract name, `narwhal.membership`"
    )
    schema_version: Literal[1] = Field(description="Contract version of the document")
    generation: int = Field(
        description="Membership generation counter. It starts at 0 and increments on each "
        "successful join or leave"
    )
    engines: list[EngineSpecOut] = Field(description="Fleet file engine entry of each member")
    leaving: list[str] = Field(description="Engines that leave the membership once drained, sorted")
    error: str = Field(default="", description="Reason the request failed. Empty on success")
    join: JoinOut | None = Field(
        default=None,
        description="Result of a join request. Null on the other requests, and on a join "
        "rejected with HTTP 422 for its body or with HTTP 503 before the router checked the "
        "entry",
    )
    pair: list[JoinOut] | None = Field(
        default=None,
        description="Result of each engine of a pair join: the prefill engine, then the decode "
        "engine. Null on the other requests, and on a pair join rejected with HTTP 422 for an "
        "entry or with HTTP 503 before the router checked the entries",
    )


class EngineBuildIn(BaseModel):
    """Next engine build and the engines that may attest it."""

    model_config = ConfigDict(extra="forbid")

    contract: dict[str, Any] = Field(
        description="Engine contract of the next build, with every field of the fleet file's "
        "`engine_contract`. The model and cache-geometry fields must match the current build"
    )
    engines: list[str] = Field(
        description="Engine IDs that may attest the next build. For a repeated request with "
        "the same contract, the router replaces the list"
    )


class CurrentBuildOut(BaseModel):
    """Current engine build and its contract fingerprint."""

    fingerprint: str = Field(
        description="Fingerprint of the contract: 16 hexadecimal digits of its SHA-256 digest"
    )
    contract: dict[str, Any] = Field(description="Engine contract fields")


class NextBuildOut(CurrentBuildOut):
    """Engine contract of the next build and the engines bound to it."""

    engines: list[str] = Field(description="Engine IDs that may attest the next build")


class EngineBuildsOut(BaseModel):
    """Engine builds document: accepted builds, the build of each member and the request result."""

    model_config = ConfigDict(serialize_by_alias=True)

    schema_id: Literal["narwhal.engine-builds"] = Field(
        alias="schema", description="Contract name, `narwhal.engine-builds`"
    )
    schema_version: Literal[1] = Field(description="Contract version of the document")
    current: CurrentBuildOut | None = Field(
        description="Current build. Null without an `engine_contract` in the fleet file"
    )
    next: NextBuildOut | None = Field(
        description="Next build. Null until the router accepts a next build, and after the router "
        "promotes or withdraws it"
    )
    engines: dict[str, Literal["current", "next"]] = Field(
        description="Engine build that each member last attested, by engine ID"
    )
    error: str = Field(default="", description="Reason the request failed. Empty on success")


class ReadmitIn(BaseModel):
    """Engines to validate and readmit, as one engine or the active wave."""

    engines: list[str] = Field(
        default_factory=list,
        description="Engines to validate and readmit, by engine ID",
    )
    wave: bool = Field(
        default=False,
        description="Whether to validate and readmit the engines of the active wave as one set",
    )


class LifecycleWaveOut(BaseModel):
    """Active restart wave and whether its engines can stop."""

    id: str = Field(
        description="ID of the active whole-wave drain, recovery or restart. Empty when none is "
        "active"
    )
    active: bool = Field(description="Whether a whole-wave operation is active")
    ready_to_stop: bool = Field(
        description="Whether a wave is active and every engine in it is `drained`"
    )


class LifecycleRouterOut(BaseModel):
    """Whether the router controls the fleet and is ready."""

    controls_fleet: bool = Field(
        description="Whether the router is not a standby and holds a valid lease, or runs "
        "without a lease store"
    )
    ready: bool = Field(
        description="Whether the router controls the fleet with healthy monitoring, has "
        "verified the engine processes against `engine_contract` when the fleet file sets one, "
        "is not held by a whole wave and has an engine available for placement"
    )
    fleet_sha256: str = Field(
        default="",
        description="SHA-256 of the router fleet file that the router loaded. Empty when its "
        "configuration did not come from a file",
    )


class LifecycleEngineOut(BaseModel):
    """Drain and readmission state of one engine."""

    state: str = Field(
        description="Lifecycle state: `active`, `draining`, `drained`, `deadline_exceeded`, "
        "`validating` or `blocked`"
    )
    draining: bool = Field(
        description="Whether a lifecycle action keeps the engine out of new placement"
    )
    accepts_new: bool = Field(description="Whether the engine is eligible for new placements")
    ready_to_stop: bool = Field(
        description="Whether the engine process can be stopped. The engine must be `drained`, "
        "its process start time must be recorded and no KV handoff may be pending. If the "
        "engine belongs to a restart wave, the wave must also be ready to stop"
    )
    resident: ResidentOut = Field(description="Requests resident on the engine in each phase")
    pending_handoffs: int = Field(
        default=0,
        description="Number of decode legs, placed or waiting, that have not completed their KV "
        "transfer from the engine",
    )
    deadline_at: float | None = Field(
        description="Drain deadline as Unix time, or the time the record was made when no drain"
        " made it. Null without a lifecycle record"
    )
    restart_required: bool = Field(
        description="Whether readmission requires an engine process that started after the drain"
    )
    leaving: bool = Field(
        default=False, description="Whether the engine leaves the membership once drained"
    )
    wave_id: str = Field(
        description="ID of the engine's restart wave. Empty when the engine is not part of a wave"
    )
    old_process_start: float | None = Field(
        description="Start time of the engine process recorded at the drain, as Unix time. Null"
        " until recorded"
    )
    new_process_start: float | None = Field(
        description="Start time of the engine process recorded at readmission, as Unix time. "
        "Null until the readmission that follows the latest drain or recovery"
    )
    checks: list[str] = Field(
        description="Checks that the engine passed in its latest readmission validation"
    )
    error: str = Field(
        description="Latest error of the lifecycle record, such as a failed check or a missed "
        "drain deadline. Empty when no error is recorded"
    )
    relaunch: bool = Field(
        default=False,
        description="Whether the engine is `blocked` after a validation that failed only on "
        "fabric handoffs while `restart_required` is false, so that a relaunch can clear it",
    )


class LifecycleViewOut(BaseModel):
    """Lifecycle state of the router, the wave and every engine."""

    engine_restart_policy: Literal["individual", "whole_wave"] = Field(
        default="individual",
        description="`recovery.engine_restart_policy`: `individual` or `whole_wave`",
    )
    process_starts: dict[str, float] = Field(
        default_factory=dict,
        description="Start time of the verified process of each engine, as Unix time, by engine ID",
    )

    router: LifecycleRouterOut = Field(description="Lease control and readiness of the router")
    wave: LifecycleWaveOut = Field(description="Active whole-wave operation")
    engines: dict[str, LifecycleEngineOut] = Field(
        description="Lifecycle state of each engine, by engine ID"
    )
    events: list[dict[str, Any]] = Field(
        description="Latest `engine_lifecycle` events, at most 200, oldest first"
    )


class HealthEngineOut(BaseModel):
    """Decode drift window counts of one engine."""

    scored: int = Field(default=0, description="Drift windows that closed with a score")
    undersampled: int = Field(
        default=0,
        description="Drift windows that closed with residuals but fewer than "
        "`recovery.health.min_samples`",
    )
    last_scored_s_ago: float | None = Field(
        default=None,
        description="Seconds since the latest scored window closed. Null before the first",
    )
    prefill_paused: bool = Field(
        default=False,
        description="Whether the drift window is paused because the engine runs prefill work",
    )
    prefill_pauses: int = Field(
        default=0,
        description="Times the drift window restarted because the engine took prefill work",
    )


class EngineStreaksOut(BaseModel):
    """Consecutive failures of one engine by failure class."""

    connection: int = Field(
        default=0,
        description="Consecutive legs that could not connect: the connection was refused or timed "
        "out, or the host did not resolve or was unreachable",
    )
    timeout: int = Field(
        default=0,
        description="Legs that timed out or failed with an error of no other class, such as a "
        "read or protocol error, since the latest health response. A successful leg does not "
        "reset it",
    )
    overload: int = Field(
        default=0,
        description="Legs that got HTTP 408 or 429, and decode legs with no first token in "
        "time, since the latest health response. A successful leg does not reset it",
    )
    inference_status: int = Field(
        default=0, description="Consecutive legs that got HTTP 401 or a 5xx status"
    )
    kv_handoff: int = Field(
        default=0, description="Consecutive prefill responses with no handoff parameters"
    )
    stream: int = Field(
        default=0,
        description="Consecutive decode streams that went silent or ended without their terminator",
    )
    liveness: int = Field(default=0, description="Consecutive liveness sweeps the engine missed")


class VerifyingOut(BaseModel):
    """Verification in progress on one engine."""

    iid: str = Field(description="Engine ID")
    kind: str = Field(description="`verify_health` or `verify_inference`")


class EjectionCountOut(BaseModel):
    """Count of ejections of one engine for one cause."""

    iid: str = Field(description="Engine ID")
    cause: str = Field(
        description="`connection`, `liveness`, `health_probe`, `inference_probe`, `drift`, "
        "`process_identity`, `profile_generation` or `role_switch`"
    )
    count: int = Field(description="Ejections of the engine for this cause")


class HoldStartCountOut(BaseModel):
    """Count of placement holds started on one engine, by kind."""

    iid: str = Field(description="Engine ID")
    kind: Literal["timed", "inference"] = Field(
        description="`timed` for a hold of `recovery.failure_quarantine_s`, `inference` for a "
        "hold until the inference probe passes"
    )
    count: int = Field(description="Holds of this kind started on the engine")


class HoldEndCountOut(BaseModel):
    """Count of placement holds ended on one engine, by kind and cause."""

    iid: str = Field(description="Engine ID")
    kind: Literal["timed", "inference"] = Field(description="`timed` or `inference`")
    cause: str = Field(
        description="Cause that ended the hold: `expired`, `superseded`, `ejected`, `unattested`, "
        "`drained` or `uncovered`, or the evidence `health`, `verification` or "
        "`lifecycle`"
    )
    count: int = Field(description="Holds of this kind on the engine that ended for this cause")


class ProbeCountOut(BaseModel):
    """Count of probes of one engine, by kind and outcome."""

    iid: str = Field(description="Engine ID")
    kind: str = Field(description="`verify_health` or `verify_inference`")
    outcome: str = Field(
        description="`passed`, `failed`, `inconclusive`, `unavailable`, `producer_failed` or "
        "`consumer_failed`"
    )
    count: int = Field(description="Probes of the engine of this kind with this outcome")


class ReadmissionCountOut(BaseModel):
    """Count of readmissions of one engine, by evidence."""

    iid: str = Field(description="Engine ID")
    evidence: str = Field(
        description="Evidence that readmitted the engine: `health` for a health response, "
        "`verification` for a passed inference probe, `lifecycle` for a readmission validation"
    )
    count: int = Field(description="Readmissions of the engine on this evidence")


class BreakerOut(BaseModel):
    """Failure streaks, verifications, holds, probes, ejections and readmissions of the engines."""

    failures: dict[str, EngineStreaksOut] = Field(
        default_factory=dict,
        description="Failure streaks of each engine by failure class, by engine ID",
    )
    verifying: list[VerifyingOut] = Field(
        default_factory=list, description="Health and inference verifications in progress"
    )
    ejections: list[EjectionCountOut] = Field(
        default_factory=list, description="Ejections counted by engine and cause"
    )
    hold_starts: list[HoldStartCountOut] = Field(
        default_factory=list, description="Holds started, counted by engine and kind"
    )
    hold_ends: list[HoldEndCountOut] = Field(
        default_factory=list, description="Holds ended, counted by engine, kind and cause"
    )
    probes: list[ProbeCountOut] = Field(
        default_factory=list, description="Verification probes counted by engine, kind and outcome"
    )
    readmissions: list[ReadmissionCountOut] = Field(
        default_factory=list, description="Readmissions counted by engine and evidence"
    )


class TimedHoldOut(BaseModel):
    """Timed placement hold on one engine."""

    iid: str = Field(description="Engine ID")
    held_s: float | None = Field(
        default=None,
        description="Seconds since the hold started",
    )
    remaining_s: float = Field(description="Seconds until the hold ends")


class InferenceHoldOut(BaseModel):
    """Placement hold on one engine until an inference probe passes."""

    iid: str = Field(description="Engine ID")
    held_s: float | None = Field(
        default=None,
        description="Seconds since the hold started",
    )
    recorded_producers: list[str] = Field(
        default_factory=list,
        description="Prefill engines of the failed decode streams that made the engine a "
        "suspect. The inference probe tries a live one of them first",
    )


class RoleSwitchHoldOut(BaseModel):
    """Engine kept out of placement until the router can send its role change."""

    iid: str = Field(description="Engine ID")
    role: str = Field(description="Role that the router assigned to the engine")
    held_s: float = Field(description="Seconds since the router first failed to send the change")
    error: str = Field(
        description="Error from the last failed attempt to send the role change (caused by file "
        "descriptor or memory exhaustion)"
    )


class HoldsOut(BaseModel):
    """Placement holds in effect."""

    timed: list[TimedHoldOut] = Field(
        default_factory=list,
        description="Holds of `recovery.failure_quarantine_s` after a failed leg",
    )
    inference: list[InferenceHoldOut] = Field(
        default_factory=list,
        description="Holds of inference suspects, which last until the inference probe passes",
    )
    role_switch: list[RoleSwitchHoldOut] = Field(
        default_factory=list,
        description="Engines waiting for the router to free file descriptors or memory before "
        "sending their role change. While a role change is pending, the controller does not move "
        "any other engine",
    )


class ResidencyOut(BaseModel):
    """Router view of the prefix cache of one engine."""

    known: bool = Field(
        description="Whether the view of the engine's prefix cache is known. An unknown view "
        "reports no cached blocks, so prefill on the engine is priced as cold"
    )
    reason: str = Field(
        description="Reason that the sidecar or the router gives for the state of the view, "
        "such as `not yet synchronized`"
    )
    epoch: str | None = Field(
        default=None,
        description="Epoch of the sidecar's residency index, which changes when the sidecar "
        "restarts. Null before the first snapshot, and after the router drops the view on a "
        "failed refresh, a missing attestation sidecar or an engine with no cache events",
    )
    sequence: int | None = Field(
        default=None,
        description="Sequence number of the latest cache event batch in the view. Null before "
        "the first snapshot, after the router drops the view, and while the sidecar has "
        "applied no batch",
    )
    block_size: int | None = Field(
        default=None,
        description="Tokens in one cache block of the engine. Null until the router reads it "
        "from a sidecar that has seen a stored block",
    )
    resident_blocks: dict[str, int] = Field(
        default_factory=dict, description="Resident block identities, counted by cache group"
    )
    resyncs: int = Field(
        default=0, description="Full snapshots that the router has read from the sidecar"
    )


class PeerReleaseOut(BaseModel):
    """Peer release rounds run for one engine and seconds to the next."""

    rounds: int = Field(
        description="Peer release rounds started for the engine since it went out of service "
        "for its current reason. A change of reason restarts the count"
    )
    next_round_s: float | None = Field(
        description="Seconds until the next round. Null when the backend's schedule has no "
        "round left"
    )


class FirstTokenCalibrationOut(BaseModel):
    """First-token deadline calibration and its status on each engine."""

    status: Literal["measured", "reused", "uncalibrated"] = Field(
        description="`measured` when every engine runs the calibrated process, `reused` when an"
        " engine restarted since the capture, `uncalibrated` without a calibration or while the"
        " router labels an engine `uncalibrated`"
    )
    captured_at_unix: float | None = Field(
        description="Unix time of the earliest calibration capture. Null when every engine is "
        "uncalibrated"
    )
    candidate_deadline_s: float | None = Field(
        description="Largest candidate first-token deadline of the calibration, in seconds. "
        "Null when every engine is uncalibrated"
    )
    engines: dict[str, Literal["measured", "reused", "uncalibrated"]] = Field(
        description="`measured`, `reused` or `uncalibrated` for each engine, by engine ID. "
        "The router labels an engine of the next engine build `uncalibrated` while the "
        "calibration file lacks the document of that build or that document lacks the engine"
    )


class StateOut(BaseModel):
    """Current router and scheduler state."""

    model_config = ConfigDict(serialize_by_alias=True)

    schema_id: Literal["narwhal.state"] = Field(
        alias="schema", description="Contract name, `narwhal.state`"
    )
    schema_version: Literal[1] = Field(description="Contract version of the document")
    journal_run: str = Field(
        default="",
        description="Journal run ID of the current router process, the `run` of its journal rows",
    )
    served: int = Field(description="Number of requests that completed without error")
    slo_met: int = Field(
        default=0,
        description="Number of completed requests that met both the TTFT and TPOT targets",
    )
    offered: int = Field(
        default=0,
        description="Completion requests received, including those rejected or refused before "
        "dispatch, apart from `admission.standby_refusals`",
    )
    unsized_offered: int = Field(
        default=0, description="Number of requests that ended before prompt sizing completed"
    )
    expired: int = Field(
        default=0,
        description="Requests that ended at `serving.queue_timeout_s`, at their request "
        "deadline or at the handoff bound",
    )
    failed: int = Field(description="Number of requests that ended in an error")
    cancelled: int = Field(
        default=0, description="Number of requests that the client cancelled before completion"
    )
    invalid_requests: int = Field(
        description="Requests rejected as malformed or unsupported before dispatch"
    )
    controller: str = Field(description="Role controller in use, always `reactive`")
    token_accounting: str = Field(
        description="How the router counts output tokens: `token_ids` from the token IDs in the"
        " stream, `reported` from the usage the engine reports, `unavailable` when "
        "the backend supports neither"
    )
    control: ControlOut = Field(
        default_factory=lambda: ControlOut(),
        description="Role controller statistics and its latest decision",
    )
    monitoring: MonitoringOut = Field(
        default_factory=lambda: MonitoringOut(),
        description="Health of the monitoring loop, event loop load and failures of each stage",
    )
    ha: HAOut = Field(description="Lease role, epoch and holder of the router")
    lifecycle: LifecycleViewOut = Field(
        description="Lifecycle state of the router, the active wave and every engine"
    )
    membership: MembershipStateOut = Field(
        default_factory=MembershipStateOut,
        description="Membership generation and counts of join and leave outcomes",
    )
    admission: AdmissionOut = Field(
        description="Admission seats, queue depths, saturation and refusal counts"
    )
    outcome_reasons: dict[str, dict[str, int]] = Field(
        default_factory=dict,
        description="Requests counted by outcome, `failed`, `rejected`, `expired` or `refused`,"
        " and reason. Every reason the router defines appears, with 0 when it has "
        "not occurred",
    )
    seats: SeatsOut = Field(
        default_factory=SeatsOut, description="Mean prompt length and seat limits of each engine"
    )
    handoff: dict[str, EngineHandoffOut] = Field(
        default_factory=dict,
        description="KV lease, renewal margin and handoff bound of each engine, by engine ID",
    )
    serving: ServingOut = Field(
        default_factory=ServingOut,
        description="Requests held by the HTTP layer, attempt and retry counts, and token totals",
    )
    http_pools: HttpPoolsOut = Field(
        description="Connection limits and pool timeout of the router's HTTP pools to the engines"
    )
    pools: PoolsOut = Field(description="Engines in the prefill role and in the decode role")
    load: LoadOut = Field(description="Observed load of the prefill and the decode role")
    thresholds: ThresholdsOut = Field(description="Role control thresholds from the configuration")
    slo: SLOOut = Field(description="TTFT and TPOT targets and their origin")
    first_token_timeout_s: float = Field(
        description="Base timeout in seconds for a decode leg's first token, excluding lent "
        "prefill and projected seat wait extensions, `engine.first_token_timeout_s`"
    )
    first_token_calibration: FirstTokenCalibrationOut = Field(
        description="First-token deadline calibration and its status on each engine"
    )
    resident: dict[str, ResidentOut] = Field(
        description="Legs resident on each engine in each phase, by engine ID"
    )
    pinned: list[str] = Field(
        default=[],
        description="Engines that keep their role because `pin` is set",
    )
    min_prefill: int = Field(
        default=1,
        description=(
            "Minimum number of prefill engines available for placement, `controller.min_prefill`"
        ),
    )
    min_decode: int = Field(
        default=1,
        description=(
            "Minimum number of decode engines available for placement, `controller.min_decode`"
        ),
    )
    below_floor: BelowFloorOut = Field(
        description="Breaches of `controller.min_prefill` and the time spent below it"
    )
    ejected: list[str] = Field(
        description="Engines ejected from placement until a readmission check passes, sorted"
    )
    peer_release: dict[str, PeerReleaseOut] = Field(
        default_factory=dict,
        description="Peer release rounds of each engine that is ejected or `drained`, "
        "`deadline_exceeded`, `validating` or `blocked`, by engine ID. Empty under the "
        "`whole_wave` restart policy",
    )
    draining: list[str] = Field(
        default=[], description="Engines that a lifecycle action keeps out of new placement, sorted"
    )
    probation: list[str] = Field(
        default=[],
        description="Engines on decode drift probation, whose placement prices carry "
        "`recovery.health.probation_penalty_s`, sorted",
    )
    health: dict[str, HealthEngineOut] = Field(
        default={},
        description="Decode drift window counts of each engine that the drift tracker has seen,"
        " by engine ID. A drift ejection or a leave drops the engine's entry",
    )
    unserved: int = Field(
        description="Leg placements for which no engine met the budget, so the scheduler chose "
        "the cheapest"
    )
    panic_bypasses: int = Field(
        description="Attempts to move an engine to decode that skipped the cooldown under "
        "sustained decode load with prefill load at most `shrink`, "
        "`controller.thresholds.panic_ratio`. A later guard can still block the move"
    )
    attainment: AttainmentOut = Field(
        default_factory=lambda: AttainmentOut(),
        description="Size and coverage of the history of SLO outcomes",
    )
    demand_history: dict[str, dict[str, int | float]] = Field(
        default_factory=dict,
        description="Size of each demand history (`unsized`, `arrivals`, `expected_decode`, "
        "`observed_decode`, `residency`), with `pending` unsized arrivals",
    )
    demand_evidence: DemandEvidenceOut = Field(
        default_factory=lambda: DemandEvidenceOut(),
        description="Demand evidence that gates a move from decode to prefill",
    )
    flips_refused: list[FlipRefusedOut] = Field(
        description="Latest 20 moves that a guard blocked or advisory mode withheld, oldest first"
    )
    flips: list[FlipOut] = Field(
        description="Latest role changes, at most `controller.flip_history`, oldest first. The "
        "router drops the entries of engines that left"
    )
    quarantined: list[str] = Field(
        default=[], description="Engines on a timed or inference hold, sorted"
    )
    holds: HoldsOut = Field(default_factory=HoldsOut, description="Holds in effect, by kind")
    breaker: BreakerOut = Field(
        default_factory=BreakerOut,
        description="Failure streaks, verifications in progress, and counts of ejections, "
        "holds, probes and readmissions",
    )
    residency: dict[str, ResidencyOut] = Field(
        default_factory=dict,
        description="Router view of the prefix cache index of each engine, by engine ID",
    )
    decode_floor: DecodeFloorOut = Field(
        description="Available decode engines against `controller.min_decode`, and the moves "
        "that restored it"
    )
