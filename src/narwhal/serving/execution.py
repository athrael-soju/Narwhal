from __future__ import annotations

import asyncio
import json
import math
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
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
    sse_token_bearing,
    sse_token_count,
    sse_token_ids,
)
from ..scheduling.prefill import prefill_seconds
from ..scheduling.scheduler.occupancy import DecodeCheck, decode_check, decode_occupancy
from ..types import Instance, Phase, Request, Role
from .admission import PlacementRefused, QueueExpired
from .completion import output_cap, reassemble
from .dispatch import placement_hold
from .handoff import handoff_bound
from .lifecycle import RequestLifecycle
from .outcomes import (
    NoEngine,
    RequestExpired,
    ResponseLimitExceeded,
    RouterHeld,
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

# The largest share of the TTFT target kept free as decode slot-wait headroom.
SLOT_HEADROOM_SHARE = 0.5


@dataclass
class PreparedAttempt:
    prefill: Instance
    decode: Instance
    handoff: HandoffLegs
    expires_at: float | None = None


def request_error(router: NarwhalRouter, body: dict[str, Any]) -> JSONResponse | None:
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
    if 0 < output_cap(body) < least:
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
    if isinstance(exc, NoEngine):
        return 503
    if isinstance(exc, EngineError):
        return 504 if exc.status in (408, 504) else 502
    if isinstance(exc, httpx.TimeoutException | TimeoutError):
        return 504
    return 502


def _failed_leg(
    state: RequestLifecycle, inst: Instance, exc: Exception, *, decode: bool, started: float
) -> None:
    if isinstance(exc, RequestExpired | ResponseLimitExceeded):
        return
    router = state.router
    reason = leg_failure_reason(exc)
    # A retry avoids every engine whose leg failed for this request. An engine that did not answer
    # at all may have lost its process, so it takes neither leg, although aggregate fallback would
    # otherwise let it. An engine that answered with an error may still serve the other leg.
    state.failed_engines["decode" if decode else "prefill"].add(inst.iid)
    if reason == "engine_dead":
        state.failed_engines["prefill"].add(inst.iid)
        state.failed_engines["decode"].add(inst.iid)
    # Without output, the producer's KV handoff may be the fault, unless the decode leg never
    # reached its engine and so read nothing of it.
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
        progressed=router.monitor.output_since(inst.iid, started),
    )
    if decode and first_output_timeout(exc):
        router.controller.safety.note_risk_event("first_token_timeout")
    if reason is not None and reason != "local_pool":
        router.scheduler.quarantine(inst.iid, router.cfg.failure_quarantine_s)


async def _place(
    state: RequestLifecycle,
    *,
    prefill: bool,
    claim: Callable[[Instance], None],
    handoff_deadline: float | None = None,
) -> Instance:
    router, req = state.router, state.request
    phase = Phase.PREFILL if prefill else Phase.DECODE
    hold = placement_hold(router, phase)
    if hold:
        raise RouterHeld(hold)
    req.phase = phase
    failed = state.failed_engines["prefill" if prefill else "decode"]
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
                    exclude=failed,
                    wait_s=wait_s,
                    check=(lambda: price_waiting(state)) if prefill else None,
                )
            )
        except QueueExpired as exc:
            # The wait timer can fire just before the bound on the router clock.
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
    exclude = set(failed)
    if not prefill:
        exclude |= _seated_decode_engines(router, req, exclude)
    try:
        inst = router.scheduler.schedule(req, exclude=exclude)
    except RuntimeError as exc:
        raise NoEngine(
            "no schedulable engines" + (" after prefill" if not prefill else "")
        ) from exc
    claim(inst)
    return inst


def _seated_decode_engines(router: NarwhalRouter, request: Request, exclude: set[str]) -> set[str]:
    """Return the decode engines that a decode leg skips.

    While an engine has a free seat, the leg skips the full engines. When every engine is full, it
    skips all but the engine whose seat the profiles project to free first.
    """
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
    )
    if occupancy is None:
        return set()

    def frees(inst: Instance) -> float:
        ends = sorted(end for (iid, _), end in occupancy.ends.items() if iid == inst.iid)
        behind = len(inst.decode) - seats[inst.iid]
        return ends[behind] if behind < len(ends) else math.inf

    first = min(pool, key=lambda inst: (frees(inst), inst.iid))
    return full - {first.iid}


def _price_admission(state: RequestLifecycle, prefill: Instance) -> float:
    router, req = state.router, state.request
    placement = router.scheduler.prefill_admission_price(req, prefill)
    elapsed = max(0.0, router._clock() - state.arrived)
    profile = router.profiles.get(prefill.iid)
    own = prefill_seconds(profile, req) if profile is not None else None
    handoff = router.scheduler.handoff_s()
    finite = math.isfinite(placement)
    state.admission_price = {
        "attempt": state.attempts + 1,
        # Resident prefill work and any probation penalty on the priced engine.
        "backlog_s": placement - own if finite and own is not None else None,
        "own_prefill_s": own,
        "elapsed_s": elapsed,
        "handoff_s": handoff,
        "price_s": placement + elapsed + handoff if finite else None,
    }
    return placement + elapsed + handoff


def _check_ttft(state: RequestLifecycle, priced: float) -> None:
    router, req = state.router, state.request
    if not router.scheduler.meets_slo(req, (0.0, priced), ttft_margin=router.cfg.admission_margin):
        raise PlacementRefused(priced, cause=ttft_refusal_cause(router, req, priced))


def _decode_slot_check(
    state: RequestLifecycle, prefill: Instance, priced: float | None
) -> DecodeCheck:
    """Check decode admission for a request priced at `priced` on `prefill`. Record the wait.

    `priced` is None for a retry, which rechecks decode as a fresh handoff without the TTFT test.
    """
    router, req = state.router, state.request
    own = (state.admission_price or {}).get("own_prefill_s")
    headroom = router.scheduler.slot_headroom.seconds(SLOT_HEADROOM_SHARE * router.cfg.slo.ttft_s)
    check = decode_check(
        router.scheduler,
        req,
        ready_s=router.scheduler.prefill_ready_s(req, prefill),
        ttft_s=priced,
        ttft_margin=router.cfg.admission_margin,
        seats=decode_seat_map(router),
        expected_output=router.controller.demand.output_estimator(),
        # A concurrent connector's prefill leg runs once its decode leg holds a seat.
        post_seat_s=own if own is not None and router.engines.kv.concurrent else 0.0,
        slot_headroom_s=headroom,
    )
    if state.admission_price is not None:
        state.admission_price["slot_wait_s"] = check.slot_wait_s
        state.admission_price["slot_headroom_s"] = headroom if check.slot_wait_s > 0 else 0.0
    return check


def _note_slot_refusal(router: NarwhalRouter, req: Request) -> None:
    """Record a slot-wait refusal and arm an early decode evaluation."""
    router.scheduler.slot_refusals.note(req)
    if router.controller.note_slot_refusal(at=router._clock()):
        router.control_wakeup.set()


def price_waiting(state: RequestLifecycle) -> float | None:
    router, req = state.router, state.request
    if router.cfg.admission != "predictive" or state.attempts:
        return None
    scheduler = router.scheduler
    live = scheduler.live_instances(exclude=state.failed_engines["prefill"])
    probation = scheduler.health.probation_set() if scheduler.health is not None else None
    phase, req.phase = req.phase, Phase.PREFILL
    try:
        # Placement takes a borrowed decode engine only in its own tier.
        tier = scheduler.own_prefill_meets(req, live, probation)
        if tier is None:
            candidates, borrowed = scheduler.prefill_pool(req, live)
            if not candidates:
                return None
            prices = (
                {inst.iid: scheduler.cost(req, inst, probation=probation) for inst in candidates}
                if borrowed
                else {}
            )
            tier = scheduler.prefill_tier(req, candidates, prices, borrowed)
        else:
            borrowed = set()
        placements = {
            inst.iid: scheduler.prefill_admission_price(req, inst, borrowed) for inst in tier
        }
        cheapest = min(tier, key=lambda inst: (placements[inst.iid], inst.iid))
        priced = _price_admission(state, cheapest)
        _check_ttft(state, priced)
        # A queued request that would wait past its TTFT budget for a decode slot is refused
        # while it waits, before it takes a prefill seat.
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
    began = router._clock()
    try:
        result = await state.wait(call)
    except Exception as exc:
        _failed_leg(state, prefill, exc, decode=False, started=began)
        raise
    finally:
        state.record_upstream_time("prefill", began)
    state.prefilled_at = router._clock()
    router.scheduler.record_answer(prefill.iid, "prefill")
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
    # A hold that drains engines answers before their absence does.
    hold = placement_hold(router, Phase.PREFILL)
    if hold:
        raise RouterHeld(hold)
    for role in (Role.PREFILL, Role.DECODE):
        if not router.scheduler.role_placeable(role):
            raise NoEngine(f"no schedulable engines for the {role.value} role")
        failed = state.failed_engines[role.value]
        if failed and not router.scheduler.role_pool(
            role, router.scheduler.live_instances(exclude=failed)
        ):
            raise NoEngine(f"no {role.value} engine remains after failed attempts")
    retry = state.attempts > 0

    def admit_prefill(prefill: Instance) -> None:
        # Price before the claim, so the engine's resident queue excludes this request.
        # Open admission records the same price without enforcing it.
        priced = _price_admission(state, prefill)
        if router.cfg.admission == "predictive":
            # A retry already passed the TTFT price; it rechecks decode as a fresh handoff.
            if not retry:
                _check_ttft(state, priced)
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
        # The decode leg must be listening before the prefill leg pushes its KV.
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
    # The producer's lease starts when prefill completes.
    bound = handoff_bound(router, prefill.iid)
    expires_at = None if bound is None or state.prefilled_at is None else state.prefilled_at + bound
    try:
        decode = await _place(
            state, prefill=False, claim=state.reserve, handoff_deadline=expires_at
        )
    except BaseException:
        # No decode leg will consume this handoff.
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
        # Ingress answers the same deadline; both give the client one body.
        return deadline_response(state)
    status = _status_of(exc)
    expired = isinstance(exc, RequestExpired | QueueExpired | HandoffExpired)
    detail = f"{type(exc).__name__}: {exc}".rstrip(": ")
    kind = "expired" if expired else state.phase
    if isinstance(exc, HandoffExpired):
        kind = "handoff_expired"
    if isinstance(exc, NoEngine):
        kind = "backend_unavailable" if state.attempts else "no_schedulable_engines"
    if isinstance(exc, NoEngine):
        public_detail = "Engine capacity is unavailable"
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
    # An unregistered status and type raises here, before the outcome settles.
    response = error_response(
        status,
        kind,
        public_detail,
        headers={"retry-after": "1"} if isinstance(exc, NoEngine) else None,
        code=kind,
    )
    terminal = "expired" if expired else "failed"
    # After output starts, the stream's terminal event carries the phase and terminal state.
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


def _failure_response(state: RequestLifecycle) -> JSONResponse:
    response: JSONResponse = state.outcome["response"]
    return response


async def serve_request(
    state: RequestLifecycle,
    endpoint: str,
    body: dict[str, Any],
    headers: dict[str, str],
) -> StreamingResponse | JSONResponse:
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
            ) = await state.wait(lambda: router.sizer.size(body))
            req.cache_checked_at = router._clock()
        finally:
            router.sizing_delays.add(router._clock() - sizing)
        # Prefill seats follow the mean sized input length.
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
    except ValueError as exc:
        return _terminal_failure(state, exc)
    state.finish("completed")
    tokens = state.outcome.get("tokens")
    if tokens is not None:
        out.setdefault(
            "usage",
            {
                "prompt_tokens": req.input_len,
                "completion_tokens": tokens,
                "total_tokens": req.input_len + tokens,
            },
        )
    return JSONResponse(content=out)


def _usage_frame(event: SseEvent) -> bool:
    data = event.data
    return isinstance(data, dict) and "usage" in data and not data.get("choices")


async def _decode_attempt(
    state: RequestLifecycle,
    prepared: PreparedAttempt,
    endpoint: str,
    body: dict[str, Any],
    headers: dict[str, str],
) -> AsyncGenerator[RelayBatch, None]:
    router = state.router
    # A lost router lease fences new prefills; a dispatched original may still decode.
    hold = placement_hold(router, Phase.DECODE)
    if hold:
        raise RouterHeld(hold)
    if prepared.expires_at is not None and router._clock() >= prepared.expires_at:
        raise HandoffExpired("KV handoff expired before decode dispatch")
    state.phase = "decode"
    state.decode_attempts += 1
    router.decode_attempts += 1
    dialect = router.engines.dialect
    strip = () if body.get("return_token_ids") else dialect.engine_output_fields
    streams_ids = dialect.token_ids and dialect.streams_token_ids(endpoint)
    engine_body = {**body, **dialect.token_id_fields()} if streams_ids else body
    options = body.get("stream_options")
    # Only a streamed client can ask for the usage frame.
    asked_usage = bool(
        body.get("stream") and isinstance(options, dict) and options.get("include_usage")
    )
    added_usage = dialect.usage_frame_counts and not asked_usage
    if added_usage:
        engine_body = {
            **engine_body,
            "stream_options": {
                **(options if isinstance(options, dict) else {}),
                "include_usage": True,
            },
        }
    handoff = prepared.handoff
    upstream = router.engines.decode(
        prepared.decode.url,
        endpoint,
        engine_body,
        headers,
        handoff.result,
        first_token_timeout_s=handoff.first_token_bound(router.cfg.first_token_timeout_s),
        request_id=state.leg_id("decode"),
        rendezvous=handoff.rendezvous,
    )
    metadata: list[str] = []
    held: list[SseEvent] = []
    metadata_bytes = 0
    began = router._clock()
    try:
        while True:
            try:
                batch = await state.wait(lambda: anext(upstream))
            except StopAsyncIteration:
                router.monitor.output_ended(state.rid)
                break
            frames: list[str] = []
            events: list[SseEvent] = []
            try:
                for event in batch:
                    ids = sse_token_ids(event) if streams_ids else None
                    if streams_ids and ids is None:
                        raise EngineError(
                            "decode",
                            prepared.decode.url,
                            502,
                            "decode output lacks valid token_ids",
                        )
                    # Without token IDs, a chunk counts as one token until the stream reports
                    # the reply's count.
                    n = len(ids) if ids is not None else sse_token_count(event)
                    if sse_token_bearing(event, dialect, endpoint):
                        now = router._clock()
                        if state.first_at is None:
                            state.first_at = now
                            if state.slot_wait_first_s is not None:
                                router.scheduler.slot_headroom.note(
                                    now - state.arrived - state.slot_wait_first_s
                                )
                        state.last_at = now
                    for _ in range(n):
                        router.monitor.output_token(prepared.decode.iid, state.rid)
                    if sse_finished(event):
                        router.monitor.output_ended(state.rid)
                    state.tokens += n
                    if dialect.reports_output_tokens and event.data is not None:
                        reported = dialect.stream_output_tokens(event.data)
                        if reported is not None:
                            state.reported_tokens = reported
                    state.decode_tokens_observed += n
                    router.decode_tokens_observed += n
                    # A non-streamed reply keeps the engine's usage; a streamed one did not ask.
                    if added_usage and body.get("stream") and _usage_frame(event):
                        continue
                    frame = rewrite_sse(event, strip=strip) + "\n\n"
                    if state.first_at is None:
                        # Before output commits the attempt, metadata buffers and keepalives drop.
                        if event.line.startswith("data:"):
                            metadata_bytes += len(frame.encode())
                            # Prompt token IDs can exceed 64 KiB; buffered metadata counts
                            # against max_response_bytes.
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
        # A decode leg without its prefill fails for the prefill's reason.
        cause = await handoff.settle(cancel=True)
        if isinstance(cause, Exception):
            state.phase = "prefill"
            raise cause from exc
        _failed_leg(state, prepared.decode, exc, decode=True, started=began)
        raise
    finally:
        try:
            await upstream.aclose()
        finally:
            state.record_upstream_time("decode", began)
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
    try:
        while True:
            buffered: list[RelayBatch] = []
            size = 0
            # A retry replaces `prepared` before this attempt's handoff is closed.
            handoff = prepared.handoff
            attempt = _decode_attempt(state, prepared, endpoint, body, headers)
            try:
                async for batch in attempt:
                    if streaming:
                        state.output_started = True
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
            # A buffered response succeeds only after endpoint-aware assembly.
            if streaming:
                state.finish("completed")
            return
    except (asyncio.CancelledError, GeneratorExit):
        state.finish("cancelled")
        raise
    except Exception as exc:
        _terminal_failure(state, exc)
        if streaming:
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
