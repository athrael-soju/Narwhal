"""ASGI middleware that admits completion requests and authenticates every other request."""

from __future__ import annotations

import asyncio
import json
import math
from typing import TYPE_CHECKING, Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..runtime.control_token import UNAUTHENTICATED_ERROR, authorized
from .lifecycle import RequestLifecycle
from .outcomes import INFLIGHT_LIMIT_MESSAGE
from .records import deadline_response, overloaded_response
from .response import RequestStreamResponse
from .saturation import saturated

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter

LIFECYCLE = "narwhal.lifecycle"
COMPLETION_PATHS = frozenset(("/v1/completions", "/v1/chat/completions"))
READ_METHODS = frozenset(("GET", "HEAD", "OPTIONS"))
OPEN_READS = {
    "/health": "The kubelet's readiness probe of each router pod and the start checks of "
    "`narwhal deploy` and the local fleet read it without a credential. It returns the router's "
    "status and engine counts.",
    "/ready": "HAProxy's health checks and external load balancers read it without a credential "
    "to find the router that controls the fleet. It returns the router's readiness, the lease "
    "epoch and holder, and the reason the router is not accepting traffic.",
    "/v1/models": "OpenAI API clients call it alongside the completion routes, without the "
    "control token. It returns only the served model.",
}
CONTROL_BODY_LIMIT = 64 * 1024
MAX_JSON_DEPTH = 500


class BodyTooLarge(Exception):
    """Request body over the byte limit."""

    pass


async def _unauthenticated(scope: Scope, receive: Receive, send: Send) -> None:
    await JSONResponse(
        UNAUTHENTICATED_ERROR, status_code=401, headers={"WWW-Authenticate": "Bearer"}
    )(scope, receive, send)


async def _overloaded(
    state: RequestLifecycle,
    message: str,
    reason: str,
    scope: Scope,
    receive: Receive,
    send: Send,
) -> None:
    response = overloaded_response(state, message, reason=reason)
    response.headers["x-request-id"] = state.rid
    async with asyncio.timeout(0):
        await response(scope, receive, send)


class ServingIngress:
    """Middleware that bounds completions in flight and requires the token off the open routes."""

    def __init__(self, app: ASGIApp, router: NarwhalRouter, control_token: str = "") -> None:
        self.app, self.router, self.control_token = app, router, control_token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle a request under the in-flight limit and the control token check."""
        if scope["type"] == "websocket":
            # The router serves no WebSocket route, and one would bypass the token check below.
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] == "http" and scope["path"] not in COMPLETION_PATHS:
            if scope["method"] not in READ_METHODS:
                await self._control(scope, receive, send)
            elif scope["path"] in OPEN_READS or self._authorized(scope):
                await self.app(scope, receive, send)
            else:
                await _unauthenticated(scope, receive, send)
            return
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        router = self.router
        state = RequestLifecycle.offered(router, dict(Headers(scope=scope)))
        scope[LIFECYCLE] = state
        limit = router.max_concurrent + router.cfg.serving.queue_capacity
        if router.ingress_inflight >= limit:
            await _overloaded(state, INFLIGHT_LIMIT_MESSAGE, "inflight_limit", scope, receive, send)
            return
        if saturated(router):
            message = (
                f"router saturated: loop lag {router.loop_lag_s:.2f}s, "
                f"request sizing {router.sizing_delays.median():.2f}s"
            )
            await _overloaded(state, message, "saturated", scope, receive, send)
            return
        router.ingress_inflight += 1
        router.ingress_high_water = max(router.ingress_high_water, router.ingress_inflight)
        started = False

        async def record_start(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                MutableHeaders(scope=message)["x-request-id"] = state.rid
                status = message["status"]
                if status >= 400 and state.terminal is None:
                    terminal = "invalid" if status in (400, 404, 413, 422) else "rejected"
                    state.finish(terminal, error=f"HTTP {status} before dispatch", status=status)
            await send(message)

        try:
            state.ingress_timer = asyncio.timeout(max(0.0, state.deadline - router._clock()))
            async with state.ingress_timer:
                await self.app(scope, receive, record_start)
        except TimeoutError:
            response = deadline_response(state, headers={"x-request-id": state.rid})
            if started:
                raise
            async with asyncio.timeout(0):
                await response(scope, receive, send)
        except ClientDisconnect:
            state.finish("cancelled")
        except asyncio.CancelledError:
            state.finish("cancelled")
            raise
        except BaseException:
            state.finish(
                "failed", error="HTTP request execution failed", status=500, reason="internal"
            )
            raise
        finally:
            state.finish("cancelled")
            router.ingress_inflight -= 1

    def _authorized(self, scope: Scope) -> bool:
        header = Headers(scope=scope).get("authorization")
        return bool(self.control_token) and authorized(header, self.control_token)

    async def _control(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._authorized(scope):
            await _unauthenticated(scope, receive, send)
            return
        try:
            body = await bounded_body(Request(scope, receive), CONTROL_BODY_LIMIT)
        except BodyTooLarge:
            await Response(status_code=413)(scope, receive, send)
            return
        except ClientDisconnect:
            return
        delivered = False

        async def replay() -> Message:
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)


async def bounded_body(request: Request, limit: int) -> bytes:
    """Request body, read up to a byte limit."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise BodyTooLarge
        body.extend(chunk)
    return bytes(body)


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text} is not a finite number")
    return value


def _too_deep(value: Any) -> bool:
    level = [value]
    for _ in range(MAX_JSON_DEPTH):
        level = [
            child
            for parent in level
            for child in (parent.values() if isinstance(parent, dict) else parent)
            if isinstance(child, dict | list)
        ]
        if not level:
            return False
    return True


def parsed_json(body: bytes) -> Any:
    """Parsed JSON body."""
    text = body.decode(json.detect_encoding(body))
    value = json.loads(text, parse_float=_finite, parse_constant=_finite)
    if text.count("[") + text.count("{") > MAX_JSON_DEPTH and _too_deep(value):
        raise ValueError("the body is nested too deeply")
    if "\\ud" in text or "\\uD" in text:
        json.dumps(value, ensure_ascii=False).encode()
    return value


async def serve_connected(
    router: NarwhalRouter, request: Request, body: dict, headers: dict[str, str]
) -> Response:
    """Serve a completion and cancel it when the client disconnects before the response."""
    serving = asyncio.create_task(
        router.serve(request.url.path, body, headers, lifecycle=request.scope[LIFECYCLE])
    )

    async def disconnected() -> None:
        try:
            while (await request.receive())["type"] != "http.disconnect":
                pass
        finally:
            serving.cancel()

    watching = asyncio.create_task(disconnected())
    handed_off = False
    try:
        # Await the serving task directly instead of asyncio.wait so the response returns without
        # waiting for extra event loop turns (which can take tens of milliseconds under load).
        outer = asyncio.current_task()
        cancels = outer.cancelling() if outer is not None else 0
        try:
            response = await serving
        except asyncio.CancelledError:
            cancelled = outer is not None and outer.cancelling() > cancels
            if watching.done() and not watching.cancelled() and not cancelled:
                watching.result()
                raise ClientDisconnect from None
            raise
        if outer is not None and outer.cancelling() > cancels:
            # Re-raise cancellation if serving suppressed it and returned normally.
            raise asyncio.CancelledError
        if watching.done():
            watching.result()
            raise ClientDisconnect from None
        handed_off = True
        # Cancel the watcher without awaiting it so its pending receive aborts immediately and the
        # streaming response can read client disconnects without waiting another loop turn.
        watching.cancel()
        return response
    finally:
        if not handed_off:
            for task in (watching, serving):
                if not task.done():
                    task.cancel()
            await asyncio.gather(watching, serving, return_exceptions=True)
            if not serving.cancelled() and serving.exception() is None:
                response = serving.result()
                if isinstance(response, RequestStreamResponse):
                    await response.aclose()
