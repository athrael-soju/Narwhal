"""Serving exceptions, outcome reasons and error responses."""

from __future__ import annotations

from typing import Any

import httpx
from fastapi.responses import JSONResponse

from ..engines.client import EngineError
from ..engines.connector import HandoffExpired
from .admission import PlacementRefused, QueueExpired


class RequestExpired(Exception):
    """Expiry of the original request deadline."""

    pass


class NoEngine(Exception):
    """Lack of a schedulable engine for a request."""

    pass


class RouterHeld(Exception):
    """Hold on placement while the router is not ready."""

    pass


class ResponseLimitExceeded(ValueError):
    """Response larger than the configured limit."""

    pass


FAILED_REASONS = (
    "no_engine",
    "engine_unreachable",
    "engine_connection",
    "engine_timeout",
    "engine_overloaded",
    "engine_rejected",
    "engine_error",
    "local_pool",
    "invalid_response",
    "response_limit",
    "internal",
)
REJECTED_REASONS = ("inflight_limit", "saturated", "not_ready")
INFLIGHT_LIMIT_MESSAGE = "router in-flight limit reached"
DEADLINE_MESSAGE = "original request deadline expired"
EXPIRED_REASONS = ("deadline", "queue_timeout", "handoff")
REFUSED_CAUSES = ("queue", "prompt", "aggregate_unpriced", "slot_wait", "kv_capacity", "tpot")
OUTCOME_REASONS = {
    "failed": FAILED_REASONS,
    "rejected": REJECTED_REASONS,
    "expired": EXPIRED_REASONS,
    "refused": REFUSED_CAUSES,
}
FAULT_PHASES = ("admission", "prefill", "decode")
ERROR_RESPONSES = frozenset(
    {
        (400, "invalid_request_error"),
        (404, "invalid_request_error"),
        (413, "request_too_large"),
        (429, "server_overloaded_error"),
        (503, "standby"),
        (503, "not_ready"),
        (503, "backend_unavailable"),
        (503, "no_schedulable_engines"),
        (504, "queue_expired"),
        (504, "request_expired"),
        (504, "expired"),
        (504, "handoff_expired"),
        *((status, phase) for status in (502, 504) for phase in FAULT_PHASES),
    }
)


def error_response(
    status: int,
    error_type: str,
    message: str,
    *,
    headers: dict[str, str] | None = None,
    **fields: Any,
) -> JSONResponse:
    """JSON error response for a registered status and error type."""
    if (status, error_type) not in ERROR_RESPONSES:
        raise ValueError(f"unregistered error response: HTTP {status} {error_type}")
    return JSONResponse(
        status_code=status,
        headers=headers,
        content={"error": {"message": message, "type": error_type, **fields}},
    )


def failure_reason(exc: BaseException, *, deadline_passed: bool) -> str:
    """Outcome reason of the exception that ended a request or an attempt."""
    if isinstance(exc, RequestExpired):
        return "deadline"
    if isinstance(exc, QueueExpired):
        return "deadline" if deadline_passed or exc.at_deadline else "queue_timeout"
    if isinstance(exc, PlacementRefused):
        return exc.cause
    if isinstance(exc, NoEngine):
        return "no_engine"
    if isinstance(exc, RouterHeld):
        return "not_ready"
    if isinstance(exc, HandoffExpired):
        return "handoff"
    if isinstance(exc, ResponseLimitExceeded):
        return "response_limit"
    if isinstance(exc, EngineError):
        cause = exc.__cause__
        if isinstance(cause, httpx.HTTPError | TimeoutError):
            return failure_reason(cause, deadline_passed=deadline_passed)
        if exc.status in (408, 429):
            return "engine_overloaded"
        if exc.status == 504:
            return "engine_timeout"
        if 400 <= exc.status < 500:
            return "engine_rejected"
        return "engine_error"
    if isinstance(exc, httpx.PoolTimeout):
        return "local_pool"
    if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
        return "engine_unreachable"
    if isinstance(exc, httpx.TimeoutException | TimeoutError):
        return "engine_timeout"
    if isinstance(exc, httpx.NetworkError | httpx.RemoteProtocolError):
        return "engine_connection"
    if isinstance(exc, ValueError):
        return "invalid_response"
    return "internal"
