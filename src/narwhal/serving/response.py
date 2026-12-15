"""Streaming response that relays decode output within the request deadline."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field

import anyio
from fastapi.responses import StreamingResponse
from starlette.requests import ClientDisconnect
from starlette.types import Message, Receive, Scope, Send

from ..engines.stream import SseEvent
from .lifecycle import RequestLifecycle
from .outcomes import DEADLINE_MESSAGE


@dataclass
class RelayBatch:
    """SSE text for the client and the events it was built from."""

    text: str
    events: list[SseEvent] = field(default_factory=list)


class RequestStreamResponse(StreamingResponse):
    """Streaming response that ends the decode stream and the request with it."""

    def __init__(
        self,
        stream: AsyncGenerator[RelayBatch, None],
        lifecycle: RequestLifecycle,
        *,
        first: RelayBatch | None = None,
    ) -> None:
        self.lifecycle = lifecycle
        self.upstream = stream
        self.first = first
        self.closed = False
        self.iterator = self._iterate()
        super().__init__(self.iterator, media_type="text/event-stream")

    async def _iterate(self) -> AsyncGenerator[str, None]:
        try:
            async for batch in self.upstream:
                yield batch.text
        finally:
            await self._close_upstream()

    async def stream_response(self, send: Send) -> None:
        """Stream remaining body chunks after sending the response head and first batch."""
        async for chunk in self.body_iterator:
            body = chunk if isinstance(chunk, bytes | memoryview) else chunk.encode(self.charset)
            await send({"type": "http.response.body", "body": body, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _send_head(self, send: Send) -> None:
        """Send the HTTP status, headers, and first response batch."""
        await send(
            {"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers}
        )
        if self.first is not None:
            first, self.first = self.first, None
            body = first.text.encode(self.charset)
            await send({"type": "http.response.body", "body": body, "more_body": True})

    async def _close_upstream(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            with anyio.CancelScope(shield=True):
                await self.upstream.aclose()
        finally:
            self.lifecycle.finish("cancelled")

    async def aclose(self) -> None:
        """Close the decode stream and finish the request."""
        try:
            await self.iterator.aclose()
        finally:
            await self._close_upstream()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the stream and end the request when the stream ends."""
        started = False
        finished = False
        error_sent = False

        async def record_send(message: Message) -> None:
            nonlocal started, finished, error_sent
            await send(message)
            if message["type"] == "http.response.start":
                started = True
            elif message["type"] == "http.response.body":
                finished = not message.get("more_body", False)
                if message.get("body") and self.lifecycle.terminal == "expired":
                    error_sent = True

        remaining = max(0.0, self.lifecycle.deadline - self.lifecycle.router._clock())
        timer = asyncio.timeout(remaining)
        try:
            async with timer:
                if self.lifecycle.ingress_timer is not None:
                    self.lifecycle.ingress_timer.reschedule(None)
                # Write the response head and first batch before Starlette starts its task group,
                # avoiding an extra event loop turn before the client receives the first token.
                try:
                    await self._send_head(record_send)
                except OSError:
                    # Translate OSError to ClientDisconnect here because Starlette only does that
                    # for sends inside its own __call__ under ASGI 2.4.
                    raise ClientDisconnect() from None
                await super().__call__(scope, receive, record_send)
        except TimeoutError:
            if not timer.expired():
                raise
            if finished:
                return
            error_type, error_code = (
                (self.lifecycle.phase, "expired") if started else ("request_expired", None)
            )
            self.lifecycle.finish(
                "expired",
                error=DEADLINE_MESSAGE,
                status=504,
                reason="deadline",
                error_type=error_type,
                error_code=error_code,
            )
            if not started or self.lifecycle.terminal != "expired":
                raise
            await self.aclose()
            error = {
                "error": {
                    "message": self.lifecycle.outcome["error"],
                    "type": self.lifecycle.phase,
                    "code": "expired",
                }
            }
            async with asyncio.timeout(0):
                await send(
                    {
                        "type": "http.response.body",
                        "body": b""
                        if error_sent
                        else ("data: " + json.dumps(error) + "\n\n").encode(),
                        "more_body": False,
                    }
                )
        finally:
            await self.aclose()
