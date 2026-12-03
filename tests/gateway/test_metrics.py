"""Test the endpoint picker's Prometheus metrics and their HTTP listener."""

from __future__ import annotations

import asyncio

import pytest

from narwhal.gateway import metrics
from narwhal.gateway import picker as p


class Writer:
    """Collect the bytes a connection handler writes and record the close."""

    def __init__(self) -> None:
        self.data, self.closed = b"", False

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


def samples(text: str) -> dict[str, str]:
    """Map each sample line of `text` from series to value."""
    return dict(line.rsplit(" ", 1) for line in text.splitlines() if not line.startswith("#"))


def test_render_writes_each_count_with_every_router_and_reason_from_zero(picker, lease):
    picker.pick()
    picker.pick(["10.0.0.2:8000"])
    picker.record(picker.pick(count=False), held=True)
    picker.observe_lease(lease("router-1:boot-1", version="2"), written=True)

    found = samples(metrics.render(picker))

    picks = [found[f'{metrics.PICKS}{{router="{pod}"}}'] for pod in ("router-0", "router-1")]
    refusals = {r: found[f'{metrics.NO_ROUTER}{{reason="{r}"}}'] for r in p.REASONS}
    assert picks == ["2", "0"]
    assert refusals == {r: "1" if r == p.OUTSIDE_SUBSET else "0" for r in p.REASONS}
    assert [found[metrics.LEASE_CHANGES], found[metrics.HELD], found[metrics.SYNCED]] == ["1"] * 3


@pytest.mark.parametrize(
    ("request_bytes", "status_line", "body"),
    [
        (b"GET /metrics HTTP/1.1\r\nhost: p\r\n\r\n", b"HTTP/1.1 200 OK", b"body\n"),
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

    await metrics.handler(lambda: "body\n")(reader, writer)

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
