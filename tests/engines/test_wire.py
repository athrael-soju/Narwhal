"""Tests for the requests, connection pool and identity checks of the wire client."""

from __future__ import annotations

import asyncio
import errno
import itertools
import logging
import socket

import httpx
import pytest

from narwhal.engines import wire as wire_module
from narwhal.engines.wire import (
    LocalFaultLog,
    LocalResourceError,
    WireClient,
    descriptors_exhausted,
    dial_tcp,
    local_failure,
    local_resource_failure,
)

from .conftest import http

pytestmark = pytest.mark.anyio


def wire(engine, **options) -> WireClient:
    """Wire client that dials the fake engine."""
    settings = {
        "max_connections": 4,
        "max_keepalive": 2,
        "connect_timeout_s": 1.0,
        "pool_timeout_s": 1.0,
        "keepalive_expiry_s": 30.0,
        "dial": engine.dial,
    }
    return WireClient(**(settings | options))


async def test_post_sends_compact_json_with_the_headers_and_reads_the_reply(engine):
    engine.reply(http(200, {"ok": True}))

    response = await wire(engine).post(
        "http://e0:8000/v1/completions?x=1", {"p": "é"}, {"x-request-id": "r1"}, timeout_s=1
    )

    [sent] = engine.sent
    assert (response.status_code, response.json(), response.text) == (
        200,
        {"ok": True},
        '{"ok": true}',
    )
    assert sent.line == "POST /v1/completions?x=1 HTTP/1.1"
    assert (sent.headers["host"], sent.headers["x-request-id"]) == ("e0:8000", "r1")
    assert sent.body == {"p": "é"}


async def test_stream_yields_a_chunked_body_as_it_arrives(engine):
    engine.reply(http(200, chunks=[b"one", b"two"]))

    async with wire(engine).stream("http://e0/", {}, {}, gap=lambda: 1.0) as response:
        body = b"".join([chunk async for chunk in response.aiter_bytes()])

    assert (response.status_code, body) == (200, b"onetwo")


async def test_a_keep_alive_connection_carries_the_next_request(engine):
    client = wire(engine)
    engine.reply(http(200, b"a", close=False))
    engine.reply(http(200, b"b"))
    await client.post("http://e0/", {}, {}, timeout_s=1)

    second = await client.post("http://e0/", {"n": 2}, {}, timeout_s=1)

    assert second.body == b"b"
    assert len(engine.peers) == 1
    assert [sent.body for sent in engine.sent] == [{}, {"n": 2}]


async def test_a_closed_reply_makes_the_next_request_dial_again(engine):
    client = wire(engine)
    engine.reply(http(200, b"a"))
    engine.reply(http(200, b"b"))

    await client.post("http://e0/", {}, {}, timeout_s=1)
    await client.post("http://e0/", {}, {}, timeout_s=1)

    assert len(engine.peers) == 2


async def test_an_idle_connection_past_its_expiry_is_replaced(engine):
    client = wire(engine, keepalive_expiry_s=0.0)
    engine.reply(http(200, b"a", close=False))
    engine.reply(http(200, b"b"))

    await client.post("http://e0/", {}, {}, timeout_s=1)
    await client.post("http://e0/", {}, {}, timeout_s=1)

    assert len(engine.peers) == 2


async def test_a_silent_engine_fails_the_read_after_the_gap(engine):
    engine.reply(http(200, chunks=[], end=False))

    async with wire(engine).stream("http://e0/", {}, {}, gap=lambda: 0.02) as response:
        with pytest.raises(httpx.ReadTimeout, match=r"0\.02s"):
            await response.aread()


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        pytest.param(b"NOT HTTP\r\n\r\n", httpx.RemoteProtocolError, id="malformed"),
        pytest.param(http(200, chunks=[b"a"], end=False), httpx.RemoteProtocolError, id="cut"),
    ],
)
async def test_a_broken_reply_fails_the_request(engine, raw, error):
    engine.reply(raw, hang_up=True)

    with pytest.raises(error):
        await wire(engine).post("http://e0/", {}, {}, timeout_s=1)


async def test_a_refused_dial_raises_a_connect_error_naming_the_engine():
    async def refuse(host: str, port: int) -> socket.socket:
        raise ConnectionRefusedError("refused")

    client = WireClient(
        max_connections=1,
        max_keepalive=1,
        connect_timeout_s=1,
        pool_timeout_s=1,
        keepalive_expiry_s=1,
        dial=refuse,
    )

    with pytest.raises(httpx.ConnectError, match="e0:9000"):
        await client.post("http://e0:9000/", {}, {}, timeout_s=1)


@pytest.mark.parametrize("number", [errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM])
async def test_a_dial_out_of_local_resources_raises_a_local_resource_error(number):
    async def exhausted(host: str, port: int) -> socket.socket:
        raise OSError(number, "no resources")

    client = WireClient(
        max_connections=1,
        max_keepalive=1,
        connect_timeout_s=1,
        pool_timeout_s=1,
        keepalive_expiry_s=1,
        dial=exhausted,
    )

    with pytest.raises(LocalResourceError, match="e0:9000") as raised:
        await client.post("http://e0:9000/", {}, {}, timeout_s=1)

    assert not isinstance(raised.value, httpx.ConnectError)
    assert client.local_faults.count == 1


def chained(*errors: BaseException) -> BaseException:
    """First error, raised while handling each next one in turn."""
    for outer, inner in itertools.pairwise(errors):
        outer.__context__ = inner
    return errors[0]


@pytest.mark.parametrize(
    ("error", "local"),
    [
        pytest.param(OSError(errno.EMFILE, "x"), True, id="emfile"),
        pytest.param(LocalResourceError("x"), True, id="local-resource-error"),
        pytest.param(
            chained(httpx.ConnectError("x"), OSError("failed"), OSError(errno.ENFILE, "x")),
            True,
            id="httpx-chain",
        ),
        pytest.param(
            ExceptionGroup("x", [OSError(errno.EMFILE, "x"), OSError(errno.EMFILE, "x")]),
            True,
            id="group",
        ),
        pytest.param(
            ExceptionGroup("x", [OSError(errno.EMFILE, "x"), ConnectionRefusedError()]),
            False,
            id="group-with-a-refusal",
        ),
        pytest.param(
            chained(httpx.ConnectError("x"), ConnectionRefusedError(errno.ECONNREFUSED, "x")),
            False,
            id="refused",
        ),
        pytest.param(
            chained(
                httpx.ConnectError("x"),
                ConnectionRefusedError(errno.ECONNREFUSED, "x"),
                OSError(errno.EMFILE, "x"),
            ),
            False,
            id="refused-after-a-local-error",
        ),
        pytest.param(httpx.ConnectError("x"), False, id="bare-connect-error"),
    ],
)
def test_local_resource_failure_reads_the_first_operating_system_error(error, local):
    assert local_resource_failure(error) is local


@pytest.mark.parametrize(
    ("number", "exhausted"),
    [(errno.EMFILE, True), (errno.ENFILE, True), (errno.EAFNOSUPPORT, False)],
)
def test_descriptors_exhausted_reports_only_a_local_socket_error(monkeypatch, number, exhausted):
    def no_socket(*args, **kwargs):
        raise OSError(number, "no socket")

    monkeypatch.setattr(wire_module.socket, "socket", no_socket)

    assert (descriptors_exhausted() is not None) is exhausted


@pytest.mark.parametrize("exhausted", [True, False], ids=["out-of-descriptors", "unknown-name"])
def test_a_resolver_error_is_local_only_while_no_socket_opens(monkeypatch, exhausted):
    error = chained(httpx.ConnectError("x"), socket.gaierror(socket.EAI_NONAME, "unknown"))
    found = OSError(errno.EMFILE, "x") if exhausted else None
    monkeypatch.setattr(wire_module, "descriptors_exhausted", lambda: found)

    assert local_failure(error) is exhausted
    assert not local_resource_failure(error)


@pytest.mark.parametrize("exhausted", [True, False], ids=["out-of-descriptors", "unknown-name"])
async def test_a_dial_whose_name_fails_to_resolve_without_descriptors_is_local(
    monkeypatch, exhausted
):
    def unresolved(*args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(wire_module.socket, "getaddrinfo", unresolved)
    found = OSError(errno.EMFILE, "Too many open files") if exhausted else None
    monkeypatch.setattr(wire_module, "descriptors_exhausted", lambda: found)

    with pytest.raises(OSError, match=r"Too many open files|Name or service not known") as raised:
        await dial_tcp("engine-0.example.com", 8000)

    assert local_resource_failure(raised.value) is exhausted
    assert isinstance(raised.value, socket.gaierror) is not exhausted


def test_local_faults_log_once_in_each_interval(caplog):
    faults = LocalFaultLog(interval_s=3600.0)

    with caplog.at_level(logging.WARNING, logger="narwhal.engines"):
        for _ in range(3):
            faults.note(OSError(errno.EMFILE, "Too many open files"))

    [record] = caplog.records
    assert "could not open 1 engine connection" in record.getMessage()
    assert faults.count == 3


async def test_a_full_pool_times_out_waiting_for_a_connection(engine):
    client = wire(engine, max_connections=1, pool_timeout_s=0.02)
    engine.reply(http(200, chunks=[], end=False))

    async with client.stream("http://e0/", {}, {}, gap=lambda: None):
        with pytest.raises(httpx.PoolTimeout, match="e0:80"):
            await client.post("http://e0/", {}, {}, timeout_s=1)


async def test_a_released_connection_wakes_a_request_waiting_for_the_pool(engine):
    client = wire(engine, max_connections=1)
    engine.reply(http(200, b"a"))
    engine.reply(http(200, b"b"))

    async with client.stream("http://e0/", {}, {}, gap=lambda: 1.0) as first:
        await first.aread()
    second = await client.post("http://e0/", {}, {}, timeout_s=1)

    assert second.body == b"b"


async def test_a_cancelled_wait_passes_its_turn_to_the_next_request(engine):
    queued = asyncio.Event()
    client = wire(engine, max_connections=1)
    for body in (b"a", b"b"):
        engine.reply(http(200, body))

    async with client.stream("http://e0/", {}, {}, gap=lambda: 1.0) as first:
        cancelled, waiting = (
            asyncio.create_task(client.post("http://e0/", {}, {}, timeout_s=1)) for _ in range(2)
        )
        asyncio.get_running_loop().call_soon(queued.set)
        await queued.wait()
        await first.aread()
    cancelled.cancel()

    assert (await waiting).body == b"b"
    assert cancelled.cancelled()


async def test_vouch_runs_once_per_connection_with_its_open_time(engine):
    client = wire(engine)
    opened: list[float] = []

    async def vouch(at: float) -> None:
        opened.append(at)

    engine.reply(http(200, b"a", close=False))
    engine.reply(http(200, b"b"))
    await client.post("http://e0/", {}, {}, timeout_s=1, vouch=vouch)
    await client.post("http://e0/", {}, {}, timeout_s=1, vouch=vouch)

    assert len(opened) == 1


async def test_a_refused_vouch_closes_the_connection_before_the_request(engine):
    client = wire(engine, max_connections=1)
    engine.reply(http(200, b"b"))

    async def refuse(at: float) -> None:
        raise httpx.ConnectError("other process")

    with pytest.raises(httpx.ConnectError, match="other process"):
        await client.post("http://e0/", {"n": 1}, {}, timeout_s=1, vouch=refuse)
    response = await client.post("http://e0/", {"n": 2}, {}, timeout_s=1)

    assert response.body == b"b"
    assert [sent.body for sent in engine.sent] == [{"n": 2}]


async def test_a_vouch_that_outlasts_the_connect_timeout_raises_connect_timeout(engine):
    engine.reply(http(200, b"a"))

    async def hang(at: float) -> None:
        await asyncio.Event().wait()

    with pytest.raises(httpx.ConnectTimeout, match="identity check"):
        await wire(engine, connect_timeout_s=0.02).post(
            "http://e0/", {}, {}, timeout_s=1, vouch=hang
        )
