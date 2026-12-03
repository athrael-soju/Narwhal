"""Tests for the metrics and the metrics listener of the endpoint picker."""

from __future__ import annotations

import asyncio

import pytest

from narwhal.gateway import metrics
from narwhal.gateway import picker as p
from narwhal.observability.metrics.families import gauge, registry

BODY = b"# HELP up Up\n# TYPE up gauge\nup 1.0\n"


class Writer:
    """Fake stream writer that keeps what it is sent."""

    def __init__(self) -> None:
        self.data, self.closed = b"", False

    def write(self, data: bytes) -> None:
        """Keep the bytes."""
        self.data += data

    async def drain(self) -> None:
        """Return at once."""
        return None

    def close(self) -> None:
        """Mark the writer as closed."""
        self.closed = True


def counts(picker: p.Picker, name: str, label: str | None = None) -> dict[str | None, float]:
    """Values of one picker metric by the value of a label."""
    found = [sample for family in metrics.render(picker) for sample in family.samples]
    return {s.labels.get(label): s.value for s in found if s.name == name}


def test_render_writes_each_count_with_every_router_and_reason_from_zero(picker, lease):
    picker.pick()
    picker.pick(["10.0.0.2:8000"])
    picker.record(picker.pick(count=False), held=True)
    picker.observe_lease(lease("router-1:boot-1", version="2"), written=True)

    assert counts(picker, metrics.PICKS, "router") == {"router-0": 2, "router-1": 0}
    refusals = counts(picker, metrics.NO_ROUTER, "reason")
    assert refusals == {r: int(r == p.OUTSIDE_SUBSET) for r in p.REASONS}
    for name in (metrics.LEASE_CHANGES, metrics.HELD, metrics.SYNCED):
        assert counts(picker, name) == {None: 1}


@pytest.mark.parametrize(
    ("request_bytes", "status_line", "body"),
    [
        (b"GET /metrics HTTP/1.1\r\nhost: p\r\n\r\n", b"HTTP/1.1 200 OK", BODY),
        (b"GET /other HTTP/1.1\r\nhost: p\r\n\r\n", b"HTTP/1.1 404 Not Found", b"not found\n"),
        (b"GET /metrics HTTP/1.1\r\n", b"", b""),
        (b"GET /" + b"a" * metrics.REQUEST_LIMIT, b"", b""),
    ],
    ids=["metrics", "other-path", "incomplete", "over-limit"],
)
@pytest.mark.anyio
async def test_the_listener_answers_get_metrics_and_closes_every_connection(
    request_bytes, status_line, body
):
    reader = asyncio.StreamReader(limit=metrics.REQUEST_LIMIT)
    reader.feed_data(request_bytes)
    reader.feed_eof()
    writer = Writer()

    await metrics.handler(registry(lambda: [gauge("up", "Up", [({}, 1)])]))(reader, writer)

    head, _, content = writer.data.partition(b"\r\n\r\n")
    assert (head.split(b"\r\n")[0], content, writer.closed) == (status_line, body, True)


@pytest.mark.anyio
async def test_the_listener_exports_the_families_of_the_picker(picker, metric_series):
    picker.pick()
    server = await metrics.serve(picker, 0, "127.0.0.1")
    async with server:
        port = server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /metrics HTTP/1.1\r\nhost: p\r\n\r\n")
        body = (await reader.read()).partition(b"\r\n\r\n")[2]
        writer.close()

    found, expected = metric_series("gateway", body.decode())

    assert found == expected
    assert all(family["series"] for family in found.values())
