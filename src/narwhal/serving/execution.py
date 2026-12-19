"""Execution of a request: admission pricing, prefill, handoff, decode and retries."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, TypeVar

import httpx
from fastapi.responses import JSONResponse, StreamingResponse

from ..engines.client import EngineError, first_output_timeout
from ..engines.connector import HandoffExpired, PrefillResult
from ..engines.handoff import HandoffLegs, PrefillLeg
from ..engines.stream import (
    SseEvent,
    rewrite_sse,
    sse_finished,
    sse_role_chunk,
    sse_token_bearing,
    sse_token_count,
    sse_token_ids,
)
from ..engines.wire import local_resource_failure
from ..scheduling.prefill import prefill_seconds
from ..scheduling.scheduler.occupancy import DecodeCheck, decode_check, decode_occupancy
from ..types import Instance, Phase, Request, Role
from .admission import PlacementRefused, QueueExpired
from .completion import output_cap, prompt_token_count, reassemble
from .dispatch import placement_hold
from .handoff import first_token_limit, handoff_bound
from .lifecycle import RequestLifecycle
from .media import has_media
from .outcomes import (
    CLIENT_ERROR_TYPES,
    NoBuildDecode,
    NoEngine,
    RequestExpired,
    ResponseLimitExceeded,
    RouterHeld,
    client_rejection,
    error_response,
    failure_reason,
)
from .records import (
    deadline_response,
    forward_headers,
    not_ready_response,
    refuse_request,
    ttft_refusal_cause,
)
from .response import RelayBatch, RequestStreamResponse
from .retry import leg_failure_reason
from .seats import decode_seat_map, decode_seats

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter

T = TypeVar("T")

SLOT_HEADROOM_SHARE = 0.5


@dataclass
class PreparedAttempt:
    """Engines and handoff of an attempt that is ready for decode or its single call."""

    prefill: Instance
    decode: Instance
    handoff: HandoffLegs
    expires_at: float | None = None
    single: bool = False


def single_leg(router: NarwhalRouter, body: dict[str, Any]) -> bool:
    """Whether the output limit is below the minimum output of an unstaged sequential connector."""
    kv = router.engines.kv
    return 0 < output_cap(body) < kv.min_output_tokens and not kv.concurrent and not kv.staged


def request_error(router: NarwhalRouter, body: dict[str, Any]) -> JSONResponse | None:
    """Error response for a body that cannot be served across a split, or None."""
    asked = body.get("model")
    if asked and asked != router.cfg.model:
        return error_response(
            404,
            "invalid_request_error",
            f"model {asked!r} is not served here; this router serves {router.cfg.model!r}",
            code="model_not_found",
        )
    for field in ("n", "best_of"):
        if int(body.get(field) or 1) > 1:
            return error_response(
                400,
                "invalid_request_error",
                f"{field} > 1 cannot be served across a split: the prefill leg "
                "runs with max_tokens=1 and the two legs would disagree on sampling width",
            )
    least = router.engines.kv.min_output_tokens
    if 0 < output_cap(body) < least and not single_leg(router, body):
        return error_response(
            400,
            "invalid_request_error",
            f"an output limit below {least} tokens cannot be served across a split: "
            f"the decode leg returns at least {least}",
        )
    return None


def _status_of(exc: BaseException) -> int:
    if isinstance(exc, RequestExpired | QueueExpired | HandoffExpired):
        return 504
    if isinstance(exc, NoEngine) or local_resource_failure(exc):
        return 503
    if isinstance(exc, EngineError):
        return 504 if exc.status in (408, 504) else 502
    if isinstance(exc, httpx.TimeoutException | TimeoutError):
        return 504
    return 502


def _failed_leg(state: RequestLifecycle, inst: Instance, exc: Exception, *, decode: bool) -> None:
    """Record a failed leg against its engine for retries, the breaker and quarantine."""
    if isinstance(exc, RequestExpired | ResponseLimitExceeded):
        return
    router = state.router
    reason = leg_failure_reason(exc)
    state.failed_engines["decode" if decode else "prefill"].add(inst.iid)
    if reason == "engine_dead":
        state.failed_engines["prefill"].add(inst.iid)
        state.failed_engines["decode"].add(inst.iid)
    if (
        decode
        and not state.output_started
        and state.prefill_iid is not None
        and not isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout)
    ):
        state.failed_engines["prefill"].add(state.prefill_iid)
    router.verifier.leg_failed(
        inst.iid,
        exc,
        prefill_iid=state.prefill_iid if decode else None,
        decode_leg=decode,
    )
    if decode and first_output_timeout(exc):
        router.controller.safety.note_risk_event("first_token_timeout")
        router.monitor.missed_first_token(inst.iid)
        return
    if reason not in (None, "local_pool", "local_resource"):
        router.scheduler.quarantine(inst.iid, router.cfg.failure_quarantine_s)


def leg_seat_wait_s(router: NarwhalRouter, state: RequestLifecycle) -> float:
    """Remaining projected decode seat wait, in seconds, at decode leg dispatch."""
    # Concurrent legs finish waiting for a decode seat before prefill ends, so their
    # first-token clock starts after the wait.
    if router.engines.kv.concurrent or state.decode_seat_at is None:
        return 0.0
    return max(0.0, state.decode_seat_at - router._clock())


def _note_late_first_token(
    state: RequestLifecycle, late_after_s: float | None, began: float, now: float
) -> None:
    if late_after_s is not None and now - began > late_after_s:
        state.router.controller.safety.note_risk_event("first_token_timeout")


async def _place(
    state: RequestLifecycle,
    *,
    prefill: bool,
    claim: Callable[[Instance], None],
    handoff_deadline: float | None = None,
) -> Instance:
    router, req = state.router, state.request
    phase = Phase.PREFILL if prefill else Phase.DECODE

    def lost_decode() -> None:
        scheduler = router.scheduler
        if scheduler.builds is not None:
            _check_build_decode(state)
            return
        out = scheduler.ejected.keys() | scheduler.draining
        pool = router.monitor.pool(Role.DECODE)
        if all(inst.iid in out for inst in pool) and scheduler.roles.busy_donors(Role.DECODE):
            raise NoEngine("no schedulable engines for the decode role")

    hold = placement_hold(router, phase)
    if hold:
        raise RouterHeld(hold)
    req.phase = phase
    failed = state.failed_engines["prefill" if prefill else "decode"]

    def excluded() -> set[str]:
        return (failed | _stranded(state)) if prefill else set(failed)

    if router.cfg.serving.queue_capacity:
        state.phase = "queue"
        began = router._clock()
        deadline, wait_s = state.deadline, None
        if prefill:
            wait_s = state.queue_budget_s
        elif handoff_deadline is not None:
            deadline = min(deadline, handoff_deadline)
        try:
            return await state.wait(
                lambda: router.dispatcher.place(
                    req,
                    deadline=deadline,
                    claim=claim,
                    exclude=excluded,
                    wait_s=wait_s,
                    check=(lambda: price_waiting(state)) if prefill else lost_decode,
                )
            )
        except QueueExpired as exc:
            if (
                exc.at_deadline
                and handoff_deadline is not None
                and handoff_deadline < state.deadline
            ):
                raise HandoffExpired(
                    "KV handoff bound reached while waiting for a decode seat"
                ) from exc
            raise
        finally:
            state.waited("prefill" if prefill else "decode", router._clock() - began)
    exclude = excluded()
    if not prefill:
        _check_build_decode(state)
        exclude |= router.scheduler.stale_decode_engines(req, exclude)
        exclude |= _seated_decode_engines(router, req, exclude)
    try:
        inst = router.scheduler.schedule(req, exclude=exclude)
    except RuntimeError as exc:
        raise NoEngine(
            "no schedulable engines" + (" after prefill" if not prefill else "")
        ) from exc
    claim(inst)
    return inst


def _stranded(state: RequestLifecycle) -> set[str]:
    """Engines of each build whose decode engines are all out of service or failed for a request."""
    router = state.router
    scheduler = router.scheduler
    builds = scheduler.builds
    if builds is None:
        return set()
    pool = scheduler.live_instances(Role.DECODE, exclude=state.failed_engines["decode"])
    served = {builds.get(inst.iid) for inst in pool}
    return {iid for iid in router.monitor.instances if builds.get(iid) not in served}


def _check_build_decode(state: RequestLifecycle) -> None:
    """Fail a decode leg if every decode engine of its build is out of service or failed for it."""
    # Roles hold while two builds are accepted, so a role change cannot add a decode engine.
    if state.request.prefill_instance in _stranded(state):
        raise NoBuildDecode("no schedulable engines of its build for the decode role")


def _seated_decode_engines(router: NarwhalRouter, request: Request, exclude: set[str]) -> set[str]:
    """Decode engines with no free seat, less the first to free one when all are full.

    Engines that tie, as when no output length is known, are ordered by the legs past their seats.
    """
    builds = router.scheduler.builds
    build = None if builds is None else builds.get(request.prefill_instance or "")
    if build is not None:
        exclude = exclude | router.scheduler.other_builds(request.prefill_instance)
    pool = router.scheduler.live_instances(Role.DECODE, exclude=exclude)
    seats = {inst.iid: decode_seats(router, inst.iid) for inst in pool}
    full = {inst.iid for inst in pool if seats[inst.iid] and len(inst.decode) >= seats[inst.iid]}
    if len(full) < len(pool) or not pool:
        return full
    occupancy = decode_occupancy(
        router.scheduler,
        request.input_len,
        seats=decode_seat_map(router),
        expected_output=router.controller.demand.output_estimator(),
        queue_unattested=True,
        build=build,
    )
    if occupancy is None:
        return set()

    def frees(inst: Instance) -> tuple[float, int]:
        ends = sorted(end for (iid, _), end in occupancy.ends.items() if iid == inst.iid)
        behind = len(inst.decode) - seats[inst.iid]
        return ends[behind] if behind < len(ends) else math.inf, behind

    first = min(pool, key=lambda inst: (*frees(inst), inst.iid))
    return full - {first.iid}


def _price_admission(state: RequestLifecycle, prefill: Instance) -> float:
    """Projected TTFT of a request on a prefill engine, saved as its admission price."""
    router, req = state.router, state.request
    scheduler = router.scheduler
    placement = scheduler.prefill_admission_price(req, prefill)
    elapsed = max(0.0, router._clock() - state.arrived)
    profile = router.profiles.get(prefill.iid)
    lends = scheduler.prefill_on_decode and prefill.role is Role.DECODE
    correction = router.monitor.prefill_correction(prefill.iid)
    own = (
        None
        if profile is None
        else correction
        * (profile.prefill_time(req.input_len) if lends else prefill_seconds(profile, req))
    )
    waits = scheduler.lent_waits()
    finite = math.isfinite(placement)
    if req.single_leg:
        handoff = decode_wait = 0.0
    else:
        handoff = scheduler.handoff_s()
        decode_wait = scheduler.decode_wait_s(prefill.iid, waits)
    price = scheduler.first_token_s(req, prefill, placement, waits) if finite else math.inf
    state.admission_price = {
        "attempt": state.attempts + 1,
        "backlog_s": placement - own if finite and own is not None else None,
        "own_prefill_s": own,
        "prefill_correction": correction,
        "elapsed_s": elapsed,
        "handoff_s": handoff,
        "decode_wait_s": decode_wait,
        "price_s": price if finite else None,
    }
    return price


def _check_ttft(state: RequestLifecycle, priced: float) -> None:
    router, req = state.router, state.request
    if not router.scheduler.meets_slo(req, (0.0, priced), ttft_margin=router.cfg.admission_margin):
        raise PlacementRefused(priced, cause=ttft_refusal_cause(router, req, priced))


def _decode_slot_check(
    state: RequestLifecycle, prefill: Instance, priced: float | None
) -> DecodeCheck:
    router, req = state.router, state.request
    own = (state.admission_price or {}).get("own_prefill_s")
    headroom = router.scheduler.slot_headroom.seconds(SLOT_HEADROOM_SHARE * router.cfg.slo.ttft_s)
    ready_s = router.scheduler.prefill_ready_s(req, prefill)
    builds = router.scheduler.builds
    # Placement skips decode engines with a stale path from this prefill engine even when every
    # fresh one is full, so admission must not count their seats.
    leg = replace(req, phase=Phase.DECODE, prefill_instance=prefill.iid)
    stale = router.scheduler.stale_decode_engines(leg, state.failed_engines["decode"])
    check = decode_check(
        router.scheduler,
        req,
        ready_s=ready_s,
        ttft_s=priced,
        ttft_margin=router.cfg.admission_margin,
        seats=decode_seat_map(router),
        expected_output=router.controller.demand.output_estimator(),
        post_seat_s=own if own is not None and router.engines.kv.concurrent else 0.0,
        slot_headroom_s=headroom,
        build=None if builds is None else builds.get(prefill.iid),
        exclude=stale,
    )
    if state.admission_price is not None:
        state.admission_price["slot_wait_s"] = check.slot_wait_s
        state.admission_price["slot_headroom_s"] = headroom if check.slot_wait_s > 0 else 0.0
    state.decode_seat_at = None
    if check.slot_wait_s > 0:
        # Retries skip the TTFT check and run decode_check with a fresh budget, so cap seat_at at
        # the request's original TTFT deadline.
        deadline = state.arrived + router.cfg.slo.ttft_s * (1.0 + router.cfg.admission_margin)
        seat_at = router._clock() + ready_s + check.slot_wait_s + headroom
        state.decode_seat_at = min(seat_at, deadline)
    return check


def _note_slot_refusal(router: NarwhalRouter, req: Request) -> None:
    router.scheduler.slot_refusals.note(req)
    if router.controller.note_slot_refusal(at=router._clock()):
        router.control_wakeup.set()


def price_waiting(state: RequestLifecycle) -> float | None:
    """Time by which a queued request must start prefill to meet its TTFT budget, or None."""
    router, req = state.router, state.request
    if router.cfg.admission != "predictive" or state.attempts:
        return None
    scheduler = router.scheduler
    live = scheduler.live_instances(exclude=state.failed_engines["prefill"])
    probation = scheduler.health.probation_set() if scheduler.health is not None else None
    phase, req.phase = req.phase, Phase.PREFILL
    try:
        candidates, borrowed = scheduler.prefill_pool(req, live)
        if not candidates:
            return None
        if borrowed:
            prices = {
                i.iid: scheduler.cost(req, i, warm=i.iid not in borrowed, probation=probation)
                for i in candidates
            }
            placed = scheduler.prefill_choice(req, candidates, prices, borrowed)
            if placed is None:
                return None
            cheapest = placed[0]
            placements = {cheapest.iid: scheduler.prefill_admission_price(req, cheapest, borrowed)}
        else:
            placements = {
                inst.iid: scheduler.prefill_admission_price(req, inst, borrowed)
                for inst in candidates
            }
            cheapest = min(candidates, key=lambda inst: (placements[inst.iid], inst.iid))
        priced = _price_admission(state, cheapest)
        _check_ttft(state, priced)
        if not req.single_leg:
            check = _decode_slot_check(state, cheapest, priced)
            if check.refusal is not None:
                if check.refusal == "slot_wait":
                    _note_slot_refusal(router, req)
                raise PlacementRefused(priced, cause=check.refusal)
    finally:
        req.phase = phase
    budget = router.cfg.slo.ttft_s * (1.0 + router.cfg.admission_margin)
    price = state.admission_price or {}
    wait = price.get("slot_wait_s", 0.0) + price.get("slot_headroom_s", 0.0)
    return state.arrived + budget - placements[cheapest.iid] - wait


async def _run_prefill(
    state: RequestLifecycle, prefill: Instance, call: Callable[[], Awaitable[T]]
) -> T:
    router = state.router
    router.monitor.prefill_sent(prefill.iid, state.request.rid)
    began = router._clock()
    try:
        result = await state.wait(call, engine=prefill.iid)
    except Exception as exc:
        _failed_leg(state, prefill, exc, decode=False)
        raise
    finally:
        served_s = state.record_upstream_time("prefill", began)
    state.prefilled_at = router._clock()
    router.scheduler.record_answer(prefill.iid, "prefill")
    router.monitor.prefill_served(prefill.iid, state.request.rid, served_s, attempt=state.attempts)
    router.monitor.first_token(prefill.iid, state.request.rid)
    return result


async def _prepare_once(
    state: RequestLifecycle,
    endpoint: str,
    body: dict[str, Any],
    headers: dict[str, str],
) -> PreparedAttempt:
    router, req = state.router, state.request
    req.prefill_instance = None
    hold = placement_hold(router, Phase.PREFILL)
    if hold:
        raise RouterHeld(hold)
    for role in (Role.PREFILL,) if req.single_leg else (Role.PREFILL, Role.DECODE):
        if not router.scheduler.role_placeable(role):
            raise NoEngine(f"no schedulable engines for the {role.value} role")
        failed = state.failed_engines[role.value]
        if failed and not router.scheduler.role_pool(
            role, router.scheduler.live_instances(exclude=failed)
        ):
            raise NoEngine(f"no {role.value} engine remains after failed attempts")
    retry = state.attempts > 0

    def admit_prefill(prefill: Instance) -> None:
        priced = _price_admission(state, prefill)
        if router.cfg.admission == "predictive":
            if not retry:
                _check_ttft(state, priced)
            if req.single_leg:
                state.reserve(prefill)
                return
            check = _decode_slot_check(state, prefill, None if retry else priced)
            if check.refusal is not None:
                if check.refusal == "slot_wait" and not retry:
                    _note_slot_refusal(router, req)
                raise PlacementRefused(priced, cause=check.refusal)
            state.slot_wait_first_s = (
                priced + check.slot_wait_s if check.slot_wait_s > 0 and not retry else None
            )
        state.reserve(prefill)

    prefill = await _place(state, prefill=True, claim=admit_prefill)
    prefill_role = prefill.role.value
    handoff = HandoffLegs(router.engines.kv, router.launches.get(prefill.iid, {}))
    if req.single_leg:
        state.begin_attempt()
        state.phase = "prefill"
        state.prefill_iid = state.decode_iid = prefill.iid
        state.prefill_role = prefill_role
        router.monitor.prefill_sent(prefill.iid, req.rid)
        return PreparedAttempt(prefill, prefill, handoff, single=True)

    def prefill_leg(request_id: str) -> PrefillLeg:
        def leg(rendezvous: dict[str, Any] | None) -> Awaitable[PrefillResult | None]:
            return _run_prefill(
                state,
                prefill,
                lambda: router.engines.run_prefill(
                    prefill.url, endpoint, body, headers, rendezvous, request_id=request_id
                ),
            )

        return leg

    if handoff.kv.concurrent:
        decode = await _place(state, prefill=False, claim=state.reserve)
        state.begin_attempt()
        state.prefill_iid, state.decode_iid = prefill.iid, decode.iid
        state.prefill_role = prefill_role
        router.note_handoff(prefill.iid, decode.iid)
        request_id = state.leg_id("prefill")
        state.phase = "decode"
        await handoff.start(prefill_leg(request_id))
        return PreparedAttempt(prefill, decode, handoff)
    state.phase = "prefill"
    state.begin_attempt()
    state.prefill_iid, state.prefill_role = prefill.iid, prefill_role
    await handoff.start(prefill_leg(state.leg_id("prefill")))
    bound = handoff_bound(router, prefill.iid)
    expires_at = None if bound is None or state.prefilled_at is None else state.prefilled_at + bound
    try:
        decode = await _place(
            state, prefill=False, claim=state.reserve, handoff_deadline=expires_at
        )
    except BaseException:
        handoff.close()
        raise
    state.decode_iid = decode.iid
    state.phase = "decode"
    return PreparedAttempt(prefill, decode, handoff, expires_at)


async def prepare_attempt(
    state: RequestLifecycle,
    endpoint: str,
    body: dict[str, Any],
    headers: dict[str, str],
) -> PreparedAttempt:
    """Place prefill and decode and start the prefill leg, with retries after a failure."""
    while True:
        try:
            return await _prepare_once(state, endpoint, body, headers)
        except Exception as exc:
            state.release()
            if not await state.retry(exc):
                raise


def _terminal_failure(state: RequestLifecycle, exc: Exception) -> JSONResponse:
    if isinstance(exc, PlacementRefused):
        response = refuse_request(state, exc)
    elif isinstance(exc, RouterHeld):
        response = not_ready_response(state.router, state, reason=str(exc))
    else:
        response = _failure(state, exc)
    state.outcome["response"] = response
    return response


def _failure(state: RequestLifecycle, exc: Exception) -> JSONResponse:
    reason = failure_reason(exc, deadline_passed=state.router._clock() >= state.deadline)
    if reason == "deadline" and not state.output_started:
        return deadline_response(state)
    dialect = state.router.engines.dialect
    router_fields = {name.rpartition(".")[2] for name in dialect.reserved_fields}
    rejection = client_rejection(
        exc,
        router_fields | set(dialect.token_id_fields()),
        [inst.url for inst in state.router.monitor.instances.values()],
    )
    if isinstance(exc, EngineError) and rejection is not None and not state.output_started:
        return _client_failure(state, exc, rejection, reason)
    status = _status_of(exc)
    expired = isinstance(exc, RequestExpired | QueueExpired | HandoffExpired)
    detail = f"{type(exc).__name__}: {exc}".rstrip(": ")
    kind = "expired" if expired else state.phase
    if isinstance(exc, HandoffExpired):
        kind = "handoff_expired"
    if isinstance(exc, NoEngine):
        kind = "backend_unavailable" if state.attempts else "no_schedulable_engines"
    local = local_resource_failure(exc)
    if isinstance(exc, NoEngine):
        public_detail = "Engine capacity is unavailable"
    elif local:
        public_detail = "Router could not open an engine connection"
    elif isinstance(exc, HandoffExpired):
        public_detail = "KV handoff expired before decode dispatch"
    elif isinstance(exc, RequestExpired | QueueExpired):
        public_detail = "Request deadline expired"
    elif isinstance(exc, ResponseLimitExceeded):
        public_detail = "Response exceeds the configured limit"
    elif isinstance(exc, ValueError):
        public_detail = "Invalid non-streaming upstream response"
    else:
        public_detail = "Upstream request failed"
    response = error_response(
        status,
        kind,
        public_detail,
        headers={"retry-after": "1"} if isinstance(exc, NoEngine) or local else None,
        code=kind,
    )
    terminal = "expired" if expired else "failed"
    error_type, error_code = (state.phase, terminal) if state.output_started else (kind, kind)
    state.finish(
        terminal,
        error=detail,
        status=status,
        reason=reason,
        error_type=error_type,
        error_code=error_code,
    )
    state.outcome["public_error"] = public_detail
    return response


def _client_failure(
    state: RequestLifecycle, exc: EngineError, rejection: str, reason: str
) -> JSONResponse:
    error_type = CLIENT_ERROR_TYPES[exc.status]
    response = error_response(exc.status, error_type, rejection)
    state.finish(
        "failed",
        error=f"{type(exc).__name__}: {exc}",
        status=exc.status,
        reason=reason,
        error_type=error_type,
        error_code=error_type,
    )
    state.outcome["public_error"] = rejection
    return response


def _failure_response(state: RequestLifecycle) -> JSONResponse:
    response: JSONResponse = state.outcome["response"]
    return response


async def serve_request(
    state: RequestLifecycle,
    endpoint: str,
    body: dict[str, Any],
    headers: dict[str, str],
) -> StreamingResponse | JSONResponse:
    """Serve one sized request and return its stream, its JSON body or its error response."""
    router, req = state.router, state.request
    body = {**body, "model": router.cfg.model}
    engine_headers = forward_headers(headers)
    try:
        sizing = router._clock()
        try:
            (
                req.input_len,
                req.cached_tokens,
                req.cache_sequences,
                req.cache_identities,
                state.input_source,
            ) = await state.wait(lambda: router.sizer.size(body))
            req.cache_checked_at = router._clock()
        finally:
            router.sizing_delays.add(router._clock() - sizing)
        router.input_lengths.add(req.input_len)
        if state.demand_observation is not None:
            req.demand_arrival = router.controller.demand.resize_arrival(
                state.demand_observation,
                req.input_len,
                req.wanted_len,
                at=state.arrived,
                cached_tokens=req.cached_tokens,
            )
            state.demand_observation = None
        prepared = await prepare_attempt(state, endpoint, body, engine_headers)
    except asyncio.CancelledError:
        state.finish("cancelled")
        raise
    except Exception as exc:
        return _terminal_failure(state, exc)
    streaming = bool(body.get("stream"))
    stream = run_decode(state, prepared, endpoint, body, engine_headers, streaming=streaming)
    if streaming:
        try:
            first = await anext(stream, None)
        except BaseException:
            await stream.aclose()
            raise
        if not state.output_started and state.outcome["error"] is not None:
            await stream.aclose()
            return _failure_response(state)
        return RequestStreamResponse(stream, state, first=first)
    events = [event async for batch in stream for event in batch.events]
    if state.outcome["error"] is not None:
        return _failure_response(state)
    try:
        out = reassemble(
            events, endpoint=endpoint, choice_fields=router.engines.dialect.choice_fields
        )
        tokens = state.measured_tokens
        # Omit usage for estimated media prompts because pixel estimates are approximate.
        prompt = state.engine_prompt_tokens
        if prompt is None and not (state.input_source == "estimate" and has_media(body)):
            prompt = req.input_len
        if tokens is not None and prompt is not None:
            out.setdefault(
                "usage",
                {
                    "prompt_tokens": prompt,
                    "completion_tokens": tokens,
                    "total_tokens": prompt + tokens,
                },
            )
        response = JSONResponse(content=out)
    except ValueError as exc:
        return _terminal_failure(state, exc)
    state.finish("completed")
    return response


def _usage_frame(event: SseEvent) -> bool:
    data = event.data
    return (
        isinstance(data, dict) and isinstance(data.get("usage"), dict) and not data.get("choices")
    )


async def _decode_attempt(
    state: RequestLifecycle,
    prepared: PreparedAttempt,
    endpoint: str,
    body: dict[str, Any],
    headers: dict[str, str],
) -> AsyncGenerator[RelayBatch, None]:
    router = state.router
    hold = placement_hold(router, Phase.DECODE)
    if hold:
        await prepared.handoff.settle(cancel=True)
        raise RouterHeld(hold)
    if prepared.expires_at is not None and router._clock() >= prepared.expires_at:
        raise HandoffExpired("KV handoff expired before decode dispatch")
    single = prepared.single
    leg = "prefill" if single else "decode"
    state.phase = leg
    if not single:
        state.decode_attempts += 1
        router.decode_attempts += 1
    dialect = router.engines.dialect
    strip = () if body.get("return_token_ids") else dialect.engine_output_fields
    streams_ids = dialect.token_ids and dialect.streams_token_ids(endpoint)
    engine_body = {**body, **dialect.token_id_fields()} if streams_ids else body
    options = body.get("stream_options")
    asked_usage = bool(
        body.get("stream") and isinstance(options, dict) and options.get("include_usage")
    )
    added_usage = dialect.counts_by_usage(endpoint) and not asked_usage
    silent_tools = dialect.silent_tools(endpoint, body)
    if added_usage:
        engine_body = {
            **engine_body,
            "stream_options": {
                **(options if isinstance(options, dict) else {}),
                "include_usage": True,
            },
        }
    handoff = prepared.handoff
    if single:
        first_token_s: float | None = router.cfg.prefill_timeout_s
        late_after_s = None
    else:
        seat_wait_s = leg_seat_wait_s(router, state)
        calibrated_s = handoff.first_token_bound(first_token_limit(router, prepared.decode.iid))
        first_token_s = handoff.first_token_bound(
            first_token_limit(router, prepared.decode.iid, seat_wait_s=seat_wait_s)
        )
        late_after_s = calibrated_s if calibrated_s and seat_wait_s else None
        router.monitor.leg_started(
            prepared.decode.iid,
            state.rid,
            first_token_s,
            calibrated_s=late_after_s,
        )
    monitor = None if single else router.monitor
    upstream = router.engines.decode(
        prepared.decode.url,
        endpoint,
        engine_body,
        headers,
        handoff.result,
        first_token_timeout_s=first_token_s,
        request_id=state.leg_id(leg),
        rendezvous=handoff.rendezvous,
        prefill=handoff.task,
        lost=lambda: prepared.decode.iid in router.scheduler.availability.lost,
        queued=(
            None
            if single
            else lambda: (
                prepared.decode.iid not in router.scheduler.availability.lost
                and router.monitor.queued(prepared.decode.iid, state.rid)
            )
        ),
        on_queued_wait=state.waited_past_limit,
        leg_label=leg,
    )
    metadata: list[str] = []
    held: list[SseEvent] = []
    metadata_bytes = 0
    began = router._clock()
    try:
        while True:
            try:
                batch = await state.wait(
                    lambda: anext(upstream),
                    engine=prepared.decode.iid if state.first_at is None else None,
                )
            except StopAsyncIteration:
                if monitor is not None:
                    monitor.output_ended(state.rid)
                break
            frames: list[str] = []
            events: list[SseEvent] = []
            try:
                for event in batch:
                    ids = sse_token_ids(event) if streams_ids else None
                    if streams_ids and (
                        ids is None
                        or (not ids and state.first_at is None and sse_token_count(event))
                    ):
                        raise EngineError(
                            "decode",
                            prepared.decode.url,
                            502,
                            "decode output lacks valid token_ids",
                        )
                    n = len(ids) if ids is not None else sse_token_count(event)
                    bearing = sse_token_bearing(event, dialect, endpoint)
                    starts = silent_tools and sse_role_chunk(event)
                    now = router._clock()
                    if (bearing or starts) and state.slot_wait_first_s is not None:
                        router.scheduler.slot_headroom.note(
                            now - state.arrived - state.slot_wait_first_s
                        )
                        state.slot_wait_first_s = None
                    if bearing:
                        if state.first_at is None:
                            state.first_at = now
                            if single:
                                state.prefilled_at = now
                            _note_late_first_token(state, late_after_s, began, now)
                        state.last_at = now
                    if monitor is not None:
                        if starts:
                            monitor.output_started(prepared.decode.iid, state.rid)
                        held_back = (
                            bearing and not n and not streams_ids and not sse_finished(event)
                        )
                        for _ in range(1 if held_back else n):
                            monitor.output_token(prepared.decode.iid, state.rid)
                        if sse_finished(event):
                            monitor.output_ended(state.rid)
                    state.tokens += n
                    if dialect.reports_output_tokens and not streams_ids and event.data:
                        reported = dialect.stream_output_tokens(event.data)
                        if reported is not None:
                            state.reported_tokens = reported
                            if monitor is not None:
                                monitor.output_counted(prepared.decode.iid, state.rid, reported)
                    if isinstance(event.data, dict) and (
                        (counted := prompt_token_count(event.data)) is not None
                    ):
                        state.engine_prompt_tokens = counted
                    state.decode_tokens_observed += n
                    router.decode_tokens_observed += n
                    if added_usage and body.get("stream") and _usage_frame(event):
                        continue
                    frame = rewrite_sse(event, strip=strip) + "\n\n"
                    if state.first_at is None:
                        if event.line.startswith("data:"):
                            metadata_bytes += len(frame.encode())
                            if (
                                len(metadata) >= 64
                                or metadata_bytes > router.cfg.serving.max_response_bytes
                            ):
                                raise ResponseLimitExceeded(
                                    "pre-output metadata exceeds serving.max_response_bytes "
                                    "or the 64-frame limit"
                                )
                            metadata.append(frame)
                            held.append(event)
                        continue
                    frames.extend(metadata)
                    events.extend(held)
                    metadata.clear()
                    held.clear()
                    frames.append(frame)
                    events.append(event)
            except Exception:
                if frames:
                    yield RelayBatch("".join(frames), events)
                raise
            if frames:
                yield RelayBatch("".join(frames), events)
        await handoff.settle(cancel=False)
        router.scheduler.record_answer(prepared.decode.iid, "decode")
    except Exception as exc:
        cause = await handoff.settle(cancel=True)
        if isinstance(cause, Exception):
            state.phase = "prefill"
            raise cause from cause.__cause__
        if single and first_output_timeout(exc):
            # A single leg's first token follows the prefill, so a late one is a prefill timeout.
            _failed_leg(state, prepared.decode, TimeoutError(str(exc)), decode=False)
        else:
            _failed_leg(state, prepared.decode, exc, decode=not single)
        raise
    finally:
        try:
            await upstream.aclose()
        finally:
            state.record_upstream_time(leg, began)
            await handoff.settle(cancel=True)


async def run_decode(
    state: RequestLifecycle,
    prepared: PreparedAttempt,
    endpoint: str,
    body: dict[str, Any],
    headers: dict[str, str],
    *,
    streaming: bool = False,
) -> AsyncGenerator[RelayBatch, None]:
    """Relay the output of an attempt, with a new attempt after a retryable failure."""
    try:
        while True:
            buffered: list[RelayBatch] = []
            size = 0
            handoff = prepared.handoff
            attempt = _decode_attempt(state, prepared, endpoint, body, headers)
            try:
                async for batch in attempt:
                    if streaming:
                        state.output_started = True
                        state.credit_retry_budget()
                        state.request.cache_identities = {}
                        yield batch
                    else:
                        size += len(batch.text.encode())
                        if size > state.router.cfg.serving.max_response_bytes:
                            raise ResponseLimitExceeded(
                                "response exceeds serving.max_response_bytes"
                            )
                        buffered.append(batch)
            except Exception as exc:
                state.release()
                if not await state.retry(exc):
                    raise
                prepared = await prepare_attempt(state, endpoint, body, headers)
                continue
            finally:
                try:
                    await attempt.aclose()
                finally:
                    handoff.close()
            if not streaming:
                for batch in buffered:
                    yield batch
            if streaming:
                state.finish("completed")
            return
    except (asyncio.CancelledError, GeneratorExit):
        state.finish("cancelled")
        raise
    except Exception as exc:
        _terminal_failure(state, exc)
        if state.output_started:
            yield RelayBatch(
                "data: "
                + json.dumps(
                    {
                        "error": {
                            "message": state.outcome["public_error"],
                            "type": state.phase,
                            "code": state.terminal,
                        }
                    }
                )
                + "\n\n"
            )
    finally:
        state.release()
