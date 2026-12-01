"""Bound retained HTTP requests before parsing and cancel work on disconnect."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .control_token import UNAUTHENTICATED_ERROR, authorized
from .lifecycle import RequestLifecycle
from .outcomes import INFLIGHT_LIMIT_MESSAGE
from .records import deadline_response, overloaded_response
from .response import RequestStreamResponse
from .saturation import saturated

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter

LIFECYCLE = "narwhal.lifecycle"
COMPLETION_PATHS = frozenset(("/v1/completions", "/v1/chat/completions"))
# Methods that change nothing. Every other request outside the completion paths is a control
# request: membership, lifecycle and trust changes, which need the control token.
READ_METHODS = frozenset(("GET", "HEAD", "OPTIONS"))
# Bytes a control request's body may hold. The largest body, a join, takes well under 4 KiB.
CONTROL_BODY_LIMIT = 64 * 1024


class BodyTooLarge(Exception):
    """The streamed request body exceeded the configured byte limit."""


async def _overloaded(
    state: RequestLifecycle,
    message: str,
    reason: str,
    scope: Scope,
    receive: Receive,
    send: Send,
) -> None:
    """Reject one request before its body is read."""
    response = overloaded_response(state, message, reason=reason)
    response.headers["x-request-id"] = state.rid
    # No admission seat is available to retain a blocked error writer.
    async with asyncio.timeout(0):
        await response(scope, receive, send)


class ServingIngress:
    """Bound body readers, queued work and response writers as one retained pool."""

    def __init__(self, app: ASGIApp, router: NarwhalRouter, control_token: str = "") -> None:
        self.app, self.router, self.control_token = app, router, control_token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Create one original owner before a completion endpoint reads its body.

        Check a control request's token before anything reads its body.
        """
        if scope["type"] == "http" and scope["path"] not in COMPLETION_PATHS:
            if scope["method"] in READ_METHODS:
                await self.app(scope, receive, send)
            else:
                await self._control(scope, receive, send)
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
                    # Routes settle their own refusals. This records any other early status.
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
            # A zero timeout cancels the write as soon as it blocks.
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

    async def _control(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Refuse a control request without the token before reading any of its body.

        Then read at most `CONTROL_BODY_LIMIT` bytes and hand the app the body it read.
        """
        header = Headers(scope=scope).get("authorization")
        if not self.control_token or not authorized(header, self.control_token):
            # The answer says nothing of the route or the token, as the routes' own refusal.
            await JSONResponse(
                UNAUTHENTICATED_ERROR, status_code=401, headers={"WWW-Authenticate": "Bearer"}
            )(scope, receive, send)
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
    """Read at most the configured bytes without trusting Content-Length."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise BodyTooLarge
        body.extend(chunk)
    return bytes(body)


async def serve_connected(
    router: NarwhalRouter, request: Request, body: dict, headers: dict[str, str]
) -> Response:
    """Watch disconnects after consuming the body and before ASGI sends the response."""

    async def disconnected() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    serving = asyncio.create_task(
        router.serve(request.url.path, body, headers, lifecycle=request.scope[LIFECYCLE])
    )
    watching = asyncio.create_task(disconnected())
    handed_off = False
    try:
        done, _ = await asyncio.wait((serving, watching), return_when=asyncio.FIRST_COMPLETED)
        if watching in done:
            watching.result()
            raise ClientDisconnect
        response = serving.result()
        handed_off = True
        return response
    finally:
        for task in (watching, serving):
            if not task.done():
                task.cancel()
        await asyncio.gather(watching, serving, return_exceptions=True)
        # A disconnect can arrive between stream preparation and iteration.
        if not handed_off and not serving.cancelled() and serving.exception() is None:
            response = serving.result()
            if isinstance(response, RequestStreamResponse):
                await response.aclose()
