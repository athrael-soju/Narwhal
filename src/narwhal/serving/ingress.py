"""ASGI middleware that admits completion requests and authenticates control requests."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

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
CONTROL_BODY_LIMIT = 64 * 1024


class BodyTooLarge(Exception):
    """Request body over the byte limit."""

    pass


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
    """Middleware that bounds completions in flight and requires the token on control routes."""

    def __init__(self, app: ASGIApp, router: NarwhalRouter, control_token: str = "") -> None:
        self.app, self.router, self.control_token = app, router, control_token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle a request under the in-flight limit and the control token check."""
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

    async def _control(self, scope: Scope, receive: Receive, send: Send) -> None:
        header = Headers(scope=scope).get("authorization")
        if not self.control_token or not authorized(header, self.control_token):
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
    """Request body, read up to a byte limit."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise BodyTooLarge
        body.extend(chunk)
    return bytes(body)


async def serve_connected(
    router: NarwhalRouter, request: Request, body: dict, headers: dict[str, str]
) -> Response:
    """Serve a completion and cancel it when the client disconnects before the response."""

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
        if not handed_off and not serving.cancelled() and serving.exception() is None:
            response = serving.result()
            if isinstance(response, RequestStreamResponse):
                await response.aclose()
