"""The endpoint picker's Prometheus metrics, and the plain HTTP listener that serves them."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable

from ..observability.metrics.exposition import metric_lines
from .picker import REASONS, Picker

PICKS = "narwhal_endpoint_picker_picks_total"
NO_ROUTER = "narwhal_endpoint_picker_no_router_total"
LEASE_CHANGES = "narwhal_endpoint_picker_lease_changes_total"
HELD = "narwhal_endpoint_picker_held_total"
SYNCED = "narwhal_endpoint_picker_synced"
REQUEST_LIMIT = 8192


def render(picker: Picker) -> str:
    """Return the metrics in the Prometheus text format, every router and reason from zero."""
    picks, refusals, changes, held = picker.counts()
    lines = [
        *metric_lines(
            PICKS,
            "Requests the endpoint picker sent to the router that holds the Lease.",
            "counter",
            [({"router": pod}, picks.get(pod, 0)) for pod in picker.pods],
        ),
        *metric_lines(
            NO_ROUTER,
            "Requests the endpoint picker answered with 503, by reason.",
            "counter",
            [({"reason": reason}, refusals.get(reason, 0)) for reason in REASONS],
        ),
        *metric_lines(
            LEASE_CHANGES,
            "Changes of the router Lease's holder or epoch the picker saw.",
            "counter",
            [({}, changes)],
        ),
        *metric_lines(
            HELD,
            "Requests the endpoint picker held while no ready router held the Lease.",
            "counter",
            [({}, held)],
        ),
        *metric_lines(
            SYNCED,
            "1 once the picker has read the Lease and every router pod.",
            "gauge",
            [({}, int(picker.synced))],
        ),
    ]
    return "\n".join(lines) + "\n"


def handler(
    body: Callable[[], str],
) -> Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]:
    """Return a connection handler that answers `GET /metrics` with `body()` and 404 otherwise."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            writer.close()
            return
        words = head.split(b"\r\n", 1)[0].split()
        if words[:2] == [b"GET", b"/metrics"]:
            status, content = "200 OK", body().encode()
        else:
            status, content = "404 Not Found", b"not found\n"
        writer.write(
            f"HTTP/1.1 {status}\r\ncontent-type: text/plain; version=0.0.4\r\n"
            f"content-length: {len(content)}\r\nconnection: close\r\n\r\n".encode()
            + content
        )
        with contextlib.suppress(ConnectionError):
            await writer.drain()
        writer.close()

    return handle


async def serve(picker: Picker, port: int, host: str | None = None) -> asyncio.Server:
    return await asyncio.start_server(
        handler(lambda: render(picker)), host, port, limit=REQUEST_LIMIT
    )
