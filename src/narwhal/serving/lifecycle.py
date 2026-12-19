"""Lifecycle of one client request, from arrival to its journal row."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, TypeVar

import httpx

from ..runtime.standby import refusals_retried
from ..types import Instance, Phase, Request
from .outcomes import DEADLINE_MESSAGE, RequestExpired, failure_reason
from .retry import transient

if TYPE_CHECKING:
    from ..scheduling.demand import ArrivalObservation
    from .router.routing import NarwhalRouter

T = TypeVar("T")

QUEUE_STAGES = ("admission", "prefill", "decode")


class RequestLifecycle:
    """State of one client request: deadline, attempts, timings and outcome."""

    def __init__(
        self,
        router: NarwhalRouter,
        request: Request,
        arrived: float,
        *,
        client_rid: str | None = None,
    ) -> None:
        self.router = router
        self.request = request
        self.rid = request.rid
        self.arrived = arrived
        self.client_rid = client_rid
        self.admitted = False
        self.deadline = arrived + router.cfg.request_timeout_s
        self.ingress_timer: asyncio.Timeout | None = None
        self.attempts = 0
        self.dispatched = False
        self.retry_reserved = False
        self.failed_engines: dict[str, set[str]] = {"prefill": set(), "decode": set()}
        self.decode_attempts = 0
        self.attempt_failures: list[dict[str, Any]] = []
        self.output_started = False
        self.retry_credited = False
        self.phase = "admission"
        self.queue_waits: dict[str, float] = {}
        self.queued_past_limit_s = 0.0
        self.attempt_queued_s = 0.0
        self.admission_price: dict[str, Any] | None = None
        self.slot_wait_first_s: float | None = None
        self.decode_seat_at: float | None = None
        self.owned: set[str] = set()
        self.terminal: str | None = None
        self.outcome: dict[str, Any] = {"error": None, "status": 200}
        self.prefill_iid: str | None = None
        self.prefill_role: str | None = None
        self.decode_iid: str | None = None
        self.prefilled_at: float | None = None
        self.first_at: float | None = None
        self.last_at: float | None = None
        self.tokens = 0
        self.reported_tokens: int | None = None
        self.sized = False
        self.input_estimate: int | None = None
        self.input_source = "estimate"
        self.engine_prompt_tokens: int | None = None
        self.demand_pending = False
        self.demand_observation: ArrivalObservation | None = None
        self.decode_tokens_observed = 0
        self.upstream_seconds = {"prefill": 0.0, "decode": 0.0}
        self.counted = False

    @classmethod
    def offered(
        cls, router: NarwhalRouter, headers: dict[str, str], *, arrived: float | None = None
    ) -> RequestLifecycle:
        """Lifecycle of a request that just arrived, counted as offered demand."""
        seen = router._clock() if arrived is None else arrived
        request = Request(str(uuid.uuid4()), input_len=0, arrived_at=seen)
        state = cls(
            router,
            request,
            seen,
            client_rid=headers.get("x-request-id"),
        )
        if not refusals_retried(router):
            state.counted = True
            router.offered += 1
        router.controller.demand.unsized_pending += 1
        state.demand_pending = True
        return state

    def credit_retry_budget(self) -> None:
        """Replenish the retry pool once per request, when output starts or the request ends."""
        if not self.retry_credited:
            self.retry_credited = True
            self.router.retry_budget.succeeded()

    def resolve_demand(self, *, retain_unsized: bool = False) -> None:
        """Settle the unsized demand counted for the request at arrival."""
        if self.demand_pending:
            self.demand_pending = False
            self.router.controller.demand.resolve_unsized(at=self.arrived, retain=retain_unsized)

    async def wait(self, operation: Callable[[], Awaitable[T]], *, engine: str | None = None) -> T:
        """Await an operation until the request deadline or engine loss."""
        remaining = self.deadline - self.router._clock()
        if remaining <= 0:
            raise RequestExpired(DEADLINE_MESSAGE)
        timer = asyncio.timeout(remaining)
        waits = self.router.first_output_waits
        try:
            async with timer:
                if engine is not None:
                    waits[timer] = (engine, self.request.rid)
                return await operation()
        except TimeoutError as exc:
            if not timer.expired():
                raise
            if engine is not None and timer not in waits:
                raise httpx.ConnectError(f"{engine} was ejected before its first output") from exc
            raise RequestExpired(DEADLINE_MESSAGE) from exc
        finally:
            waits.pop(timer, None)

    def admit(self) -> None:
        """Take an admission seat for the request."""
        self.admitted = True
        self.router.inflight += 1
        self.router._seat_since[self.rid] = self.router._clock()

    def reserve(self, instance: Instance) -> None:
        """Record the request as dispatched to an engine."""
        self.router.monitor.dispatched(instance.iid, self.request)
        self.owned.add(instance.iid)

    def release(self) -> None:
        """Release the request from every engine that holds it."""
        while self.owned:
            self.router.monitor.finished(self.owned.pop(), self.rid)
        self.router.monitor.waiting.pop(self.rid, None)

    @property
    def queue_wait_s(self) -> float:
        """Seconds the request waited across every queue."""
        return sum(self.queue_waits.values())

    @property
    def queue_budget_s(self) -> float:
        """Seconds of queue timeout left for admission and prefill."""
        spent = self.queue_waits.get("admission", 0.0) + self.queue_waits.get("prefill", 0.0)
        return self.router.cfg.serving.queue_timeout_s - spent

    def waited(self, stage: str, seconds: float) -> None:
        """Add queue wait time to a stage."""
        self.queue_waits[stage] = self.queue_waits.get(stage, 0.0) + seconds

    def waited_past_limit(self, seconds: float) -> None:
        """Add time that a queued decode leg waited past its first-token limit."""
        self.queued_past_limit_s += seconds
        self.attempt_queued_s += seconds

    def begin_attempt(self) -> None:
        """Start a dispatch attempt and clear the timings of the previous one."""
        self.attempts += 1
        self.dispatched = True
        if self.retry_reserved:
            self.retry_reserved = False
            self.router.retry_budget.spend()
        self.router.prefill_attempts += 1
        if self.attempts > 1:
            self.router.retry_attempts += 1
        self.tokens = 0
        self.reported_tokens = None
        self.first_at = self.last_at = self.prefilled_at = None
        self.prefill_iid = self.decode_iid = self.prefill_role = None
        self.request.output_len = 0

    def leg_id(self, phase: str) -> str:
        """Request id sent to an engine for one leg of the current attempt."""
        return f"{self.rid}-a{self.attempts}-{phase}"

    def record_upstream_time(self, phase: str, began: float) -> float:
        """Add the time spent in an engine call to the totals of its phase, and return it."""
        elapsed = max(0.0, self.router._clock() - began)
        self.upstream_seconds[phase] += elapsed
        self.router.upstream_seconds[phase] += elapsed
        return elapsed

    async def retry(self, exc: BaseException) -> bool:
        """Record a failed attempt, then back off and return True when a retry is allowed."""
        router = self.router
        policy = router.cfg.serving.retry_policy()
        retryable = transient(exc)
        now = router._clock()
        reason = failure_reason(exc, deadline_passed=now >= self.deadline)
        failure: dict[str, Any] = {
            "at": now,
            "attempt": self.attempts if self.dispatched else self.attempts + 1,
            "phase": self.phase,
            "reason": reason,
            "prefill_iid": self.prefill_iid,
            "decode_iid": self.decode_iid,
            "error_type": type(exc).__name__,
            "error_message": str(exc)[:240],
            "status": getattr(exc, "status", None),
            "transient": retryable,
            "output_started": self.output_started,
            "queued_past_limit_s": self.attempt_queued_s,
            "retry_scheduled": False,
            "backoff_s": None,
        }
        self.attempt_queued_s = 0.0
        self.attempt_failures.append(failure)
        router.attempt_failures[self.phase, reason] += 1
        if not self.dispatched:
            self.release_retry_credit()
            failure["retry_reason"] = "not_dispatched"
            return False
        if self.output_started:
            failure["retry_reason"] = "output_started"
            return False
        if not 0 < self.attempts < policy.max_attempts:
            failure["retry_reason"] = "attempt_limit"
            return False
        if not retryable:
            failure["retry_reason"] = "non_transient"
            return False
        delay = policy.delay(self.attempts)
        if self.router._clock() + delay >= self.deadline:
            failure["retry_reason"] = "original_deadline"
            return False
        if not self.router.retry_budget.reserve():
            failure["retry_reason"] = "shared_budget"
            return False
        self.retry_reserved = True
        failure.update(retry_scheduled=True, retry_reason="allowed", backoff_s=delay)
        self.release()
        self.dispatched = False
        self.phase = "backoff"
        self.request.phase = Phase.PREFILL
        self.router.monitor.waiting[self.rid] = self.request
        await self.wait(lambda: asyncio.sleep(delay))
        self.phase = "admission"
        return True

    def release_retry_credit(self) -> None:
        """Return a reserved retry credit to the shared budget."""
        if self.retry_reserved:
            self.retry_reserved = False
            self.router.retry_budget.release()

    @property
    def measured_tokens(self) -> int | None:
        """Output tokens counted by the router or reported by the engine."""
        if self.reported_tokens is None and self.router.engines.dialect.token_ids:
            return self.tokens
        return self.reported_tokens

    def finish(
        self,
        terminal: str,
        *,
        error: str | None = None,
        status: int = 200,
        reason: str | None = None,
        error_type: str | None = None,
        error_code: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Close the request once: count its outcome and write its journal row."""
        if self.terminal is not None:
            return
        if terminal == "cancelled" and self.router._clock() >= self.deadline:
            terminal, error, status, reason = "expired", DEADLINE_MESSAGE, 504, "deadline"
            error_type, error_code = (
                (self.phase, "expired") if self.output_started else ("request_expired", None)
            )
        self.terminal = terminal
        router = self.router
        req = self.request
        self.release_retry_credit()
        attempt = not self.counted and terminal == "rejected" and refusals_retried(router)
        if not self.counted and not attempt:
            self.counted = True
            router.offered += 1
        if not self.sized and not attempt:
            router.unsized_offered += 1
        self.resolve_demand(retain_unsized=terminal != "invalid")
        self.release()
        measured = self.measured_tokens
        self.outcome.update(error=error, status=status, tokens=measured, terminal=terminal)
        if terminal == "cancelled":
            self.outcome["cancelled"] = True
        counter = {
            "completed": "served",
            "failed": "failed",
            "refused": "refused",
            "rejected": "rejected",
            "expired": "expired",
            "cancelled": "cancelled",
            "invalid": "invalid_requests",
        }[terminal]
        if attempt:
            reason = reason or "unclassified"
            router.standby_refusals[reason] += 1
            extra = {**(extra or {}), "standby_refusal": True}
        else:
            setattr(router, counter, getattr(router, counter) + 1)
            if terminal in router.outcome_reasons:
                reason = reason or "unclassified"
                router.outcome_reasons[terminal][reason] += 1
            else:
                reason = None
        if completed := terminal == "completed":
            error_type = error_code = None
            if self.attempts > 1:
                router.served_after_retry += 1
        if self.admitted:
            self.admitted = False
            router._release_seat(self.rid)
        for stage, waited in self.queue_waits.items():
            router.queue_wait[stage].observe(waited)
        prefill_s = None if self.prefilled_at is None else self.prefilled_at - self.arrived
        first_s = None if self.first_at is None else self.first_at - self.arrived
        tpot_s = (
            (self.last_at - self.prefilled_at) / (measured - 1)
            if measured is not None
            and self.last_at is not None
            and self.prefilled_at is not None
            and measured > 1
            else None
        )
        decode_tpot_s = (
            (self.last_at - self.first_at) / (measured - 1)
            if measured is not None
            and self.last_at is not None
            and self.first_at is not None
            and measured > 1
            else None
        )
        if completed:
            self.credit_retry_budget()
            if measured is not None:
                router.output_tokens += measured
                router.controller.saw_completion(req.input_len, req.wanted_len, measured)
        ttft_ok = completed and prefill_s is not None and prefill_s <= router.cfg.slo.ttft_s
        tpot_ok = (
            (completed and (tpot_s is None or tpot_s <= router.cfg.slo.tpot_s))
            if self.prefilled_at is not None
            else True
        )
        if terminal not in ("cancelled", "rejected", "invalid"):
            router.scheduler.note_outcome(ttft_ok, tpot_ok)
        if ttft_ok and tpot_ok:
            router.slo_met += 1
        if prefill_s is not None:
            router.ttft.observe(prefill_s)
        if tpot_s is not None:
            router.tpot.observe(tpot_s)
        row: dict[str, Any] = {
            "rid": self.rid,
            "client_rid": self.client_rid,
            "arrived": self.arrived,
            "input_len": req.input_len,
            "input_sized": self.sized,
            "input_len_source": self.input_source,
            "input_estimate": self.input_estimate,
            "wanted_len": req.wanted_len,
            "output_len": measured,
            "ttft_s": prefill_s,
            "tpot_s": tpot_s,
            "first_byte_s": first_s,
            "decode_tpot_s": decode_tpot_s,
            "queue_wait_s": self.queue_wait_s,
            "queue_waits": {stage: self.queue_waits.get(stage) for stage in QUEUE_STAGES},
            "queued_past_limit_s": self.queued_past_limit_s,
            "admission_price": self.admission_price,
            "duration_s": router._clock() - self.arrived,
            "attempts": self.attempts,
            "decode_attempts": self.decode_attempts,
            "attempt_failures": self.attempt_failures.copy(),
            "decode_tokens_observed": (
                self.decode_tokens_observed
                if measured is not None
                and self.reported_tokens is None
                and router.engines.dialect.token_ids
                else None
            ),
            "upstream_seconds": self.upstream_seconds.copy(),
            "prefill_iid": self.prefill_iid,
            "prefill_role": self.prefill_role,
            "decode_iid": self.decode_iid,
            "crossed": self.decode_iid is not None and self.decode_iid != self.prefill_iid,
            "single_leg": req.single_leg,
            "cached_tokens": dict(req.cached_tokens),
            "cache_placement": req.cache_placement,
            "token_accounting": (
                "reported" if self.reported_tokens is not None else router._token_accounting()
            ),
            "error": error,
            "status": 200 if self.output_started else (None if terminal == "cancelled" else status),
            "error_type": error_type,
            "error_code": error_code,
            "reason": reason,
            "terminal": terminal,
        }
        if terminal == "cancelled":
            row.update(cancelled=True, cancelled_phase=self.phase)
        elif terminal in ("refused", "rejected", "expired"):
            row[terminal] = True
        if extra:
            row.update(extra)
        router.journal.write(row)
