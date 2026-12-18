"""Serving exceptions, outcome reasons and error responses."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi.responses import JSONResponse

from ..engines.client import EngineError
from ..engines.connector import HandoffExpired
from ..engines.wire import local_resource_failure
from .admission import PlacementRefused, QueueExpired


class RequestExpired(Exception):
    """Expiry of the original request deadline."""

    pass


class NoEngine(Exception):
    """Lack of a schedulable engine for a request."""

    pass


class NoBuildDecode(NoEngine):
    """Lack of a schedulable decode engine in the engine build of a request's prefill engine."""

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
    "local_resource",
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
        (422, "invalid_request_error"),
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
        *((status, phase) for status in (502, 503, 504) for phase in FAULT_PHASES),
    }
)


CLIENT_ERROR_TYPES = {
    400: "invalid_request_error",
    413: "request_too_large",
    422: "invalid_request_error",
}
# _ADDRESS is slow on long text.
_MAX_SEARCHED = 1000
_ADDRESS = re.compile(
    r"\b[a-z][a-z0-9+.-]*://\S+"
    r"|\[[0-9a-f:.]+\](?::\d+)?"
    r"|(?<![\w:.])(?=[0-9a-f:.]*[0-9a-f])(?:"
    r"(?:[0-9a-f]{1,4}:){7}[0-9a-f]{1,4}"
    r"|(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*)?::(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*)?"
    r"(?::\d{1,3}(?:\.\d{1,3}){3})?"
    r")(?![\w:.])"
    r"|\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"
    r"|\b[a-z][a-z0-9-]*(?:\.[a-z0-9-]+)+:\d{1,5}\b"
    r"|\blocalhost(?::\d{1,5})?\b",
    re.IGNORECASE,
)
_ECHOED_KEYS = frozenset({"input", "input_value", "ctx", "url"})
_ECHOED_VALUE = re.compile(r"input_value=(?:'[^']*'|\"[^\"]*\"|\S+)")


def _engine_message(detail: str) -> str:
    try:
        payload = json.loads(detail)
    except ValueError:
        return detail
    if not isinstance(payload, dict):
        return detail
    error = payload.get("error")
    message = error.get("message") if isinstance(error, dict) else error
    message = message or payload.get("message") or payload.get("detail")
    if isinstance(message, list):
        message = "; ".join(
            str(item.get("msg", item)) if isinstance(item, dict) else str(item) for item in message
        )
    return str(message or "")


def _error_location(detail: str) -> str:
    try:
        payload = json.loads(detail)
    except ValueError:
        return _ECHOED_VALUE.sub("", detail)
    parts: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key not in _ECHOED_KEYS:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif value is not None:
            parts.append(_ECHOED_VALUE.sub("", str(value)))

    walk(payload)
    return "\n".join(parts)


def client_rejection(
    exc: BaseException, router_fields: Iterable[str], engine_urls: Iterable[str] = ()
) -> str | None:
    """Engine message for a rejected request, or None."""
    if not (
        isinstance(exc, EngineError)
        and exc.leg in ("tokenize", "prefill", "decode")
        and exc.status in CLIENT_ERROR_TYPES
        and exc.__cause__ is None
    ):
        return None
    try:
        location, message = _error_location(exc.reply), _engine_message(exc.reply)
    except RecursionError:
        unescaped = re.sub(r"\\[bfnrt]", " ", exc.reply)
        location, message = _ECHOED_VALUE.sub("", unescaped), ""
    # UTF-8 cannot encode unpaired surrogates.
    message = message[:_MAX_SEARCHED].encode(errors="replace").decode()
    # SGLang messages use "bootstrap room" for bootstrap_room.
    names = "|".join(re.escape(name).replace("_", "[_ ]") for name in router_fields)
    if names and re.search(rf"\b(?:{names})\b", location, re.IGNORECASE):
        return None
    reason = _ADDRESS.sub("<engine>", message)
    hosts = {urlsplit(url).hostname for url in (exc.url, *engine_urls)} - {None}
    for host in sorted(map(str, hosts), key=len, reverse=True):
        engine = rf"(?<![\w.-]){re.escape(host)}(?::\d{{1,5}})?(?![\w-]|\.\w)"
        reason = re.sub(engine, "<engine>", reason, flags=re.IGNORECASE)
    return reason.strip()[:500] or "The engine rejected the request"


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
    if local_resource_failure(exc):
        return "local_resource"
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
