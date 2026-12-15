"""Tests for the exit status and the open file limit of `narwhal-serve`."""

from __future__ import annotations

import asyncio
import errno
import logging
import resource
import socket
import sys

import pytest
import uvicorn
from uvicorn.config import STARTUP_FAILURE

from narwhal import cli
from narwhal.cli import OPEN_MAX, raise_open_file_limit, serve
from narwhal.runtime.listeners import ACCEPT_LISTENERS, add_listeners

UNLIMITED = resource.RLIM_INFINITY


@pytest.fixture(autouse=True)
def limits(monkeypatch, tmp_path):
    """Fake open file limits, as a [soft, hard] list that setrlimit raises up to fs.nr_open.

    Without the fs.nr_open file, as on macOS, setrlimit refuses a soft limit above OPEN_MAX.
    """
    current = [1024, 524288]
    nr_open = tmp_path / "nr_open"
    nr_open.write_text("1048576\n")
    monkeypatch.setattr(cli, "NR_OPEN_PATH", nr_open)

    def setrlimit(kind: int, values: tuple[int, int]) -> None:
        assert kind == resource.RLIMIT_NOFILE
        ceiling = int(nr_open.read_text()) if nr_open.exists() else OPEN_MAX
        if values[0] > ceiling:
            raise ValueError("not allowed")
        current[:] = values

    monkeypatch.setattr(resource, "getrlimit", lambda kind: tuple(current))
    monkeypatch.setattr(resource, "setrlimit", setrlimit)
    return current


@pytest.mark.parametrize(
    ("options", "named"),
    [
        (["--port", "65536"], "--port"),
        (["--max-concurrent", "0"], "--max-concurrent"),
        (["--max-concurrent", "5"], "max_connections"),
        (["--graceful-timeout", "-1"], "--graceful-timeout"),
        (["--shutdown-drain", "nan"], "--shutdown-drain"),
        (["--standby-probe-interval", "inf"], "--standby-probe-interval"),
        (["--standby-probe-interval", "0"], "--standby-probe-interval"),
        (["--standby-takeover-after", "0"], "--standby-takeover-after"),
        (["--standby-max-handoff-age", "0"], "--standby-max-handoff-age"),
        (["--lease-path", "lease.json", "--lease-ttl", "1.5"], "--lease-ttl"),
        (["--standby-of", "http://primary:8000"], "--standby-of"),
        (["--first-start-primary"], "--first-start-primary"),
    ],
    ids=lambda value: " ".join(value) if isinstance(value, list) else None,
)
def test_an_invalid_argument_exits_with_status_2_naming_it(
    fleet_file, router_token, capsys, options, named
):
    with pytest.raises(SystemExit) as excinfo:
        serve(["--fleet", str(fleet_file), "--port", "0", *options])

    assert excinfo.value.code == 2
    assert named in capsys.readouterr().err


def test_a_port_in_use_exits_with_status_1_before_the_fleet_loads(tmp_path, capsys):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]

        status = serve(["--fleet", str(tmp_path / "missing.json"), "--port", str(port)])

    assert status == 1
    assert f"narwhal-serve: bind 127.0.0.1:{port}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("fleet", "token", "named"),
    [
        ("missing", "", "load fleet"),
        ("{}", "", "load fleet"),
        (None, "", "NARWHAL_ROUTER_TOKEN"),
        (None, "abc123", "NARWHAL_ROUTER_TOKEN"),
    ],
    ids=["missing-fleet", "invalid-fleet", "no-token", "short-token"],
)
def test_a_bad_fleet_or_router_token_exits_with_status_2_naming_it(
    fleet_file, monkeypatch, capsys, fleet, token, named
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", token)
    if fleet == "missing":
        fleet_file.unlink()
    elif fleet is not None:
        fleet_file.write_text(fleet)

    status = serve(["--fleet", str(fleet_file), "--port", "0"])

    assert status == 2
    assert named in capsys.readouterr().err


@pytest.mark.parametrize(
    ("before", "nr_open", "after"),
    [
        ([1024, 524288], 1048576, [524288, 524288]),
        ([1024, 524288], 65536, [65536, 524288]),
        ([1024, UNLIMITED], 1048576, [1048576, UNLIMITED]),
        ([256, UNLIMITED], None, [OPEN_MAX, UNLIMITED]),
        ([4096, 4096], 1048576, [4096, 4096]),
        ([UNLIMITED, UNLIMITED], 1048576, [UNLIMITED, UNLIMITED]),
    ],
    ids=["hard", "nr-open-below-hard", "unlimited-hard", "macos", "already-raised", "unlimited"],
)
def test_raise_open_file_limit_to_hard_limit(limits, tmp_path, caplog, before, nr_open, after):
    limits[:] = before
    if nr_open is None:
        (tmp_path / "nr_open").unlink()
    else:
        (tmp_path / "nr_open").write_text(f"{nr_open}\n")

    with caplog.at_level(logging.INFO, logger="narwhal.server"):
        raised = raise_open_file_limit()

    assert (limits, raised) == (after, after[0])
    assert "open file limit" in caplog.text


def test_refused_open_file_limit_keeps_value_and_warns(limits, monkeypatch, caplog):
    def refuse(kind: int, values: tuple[int, int]) -> None:
        raise ValueError("not allowed")

    monkeypatch.setattr(resource, "setrlimit", refuse)

    with caplog.at_level(logging.INFO, logger="narwhal.server"):
        assert raise_open_file_limit() == 1024

    assert "the system refused open file limits of 524288: not allowed" in caplog.text


def test_missing_resource_module_returns_none(monkeypatch):
    monkeypatch.setitem(sys.modules, "resource", None)

    assert raise_open_file_limit() is None


def test_serve_raises_open_file_limit_on_startup(limits, tmp_path):
    serve(["--fleet", str(tmp_path / "missing.json"), "--port", "0"])

    assert limits == [524288, 524288]


async def _no_content(scope, receive, send) -> None:
    if scope["type"] == "lifespan":
        while (message := await receive())["type"] != "lifespan.shutdown":
            await send({"type": "lifespan.startup.complete"})
        LIFESPAN.append(message["type"])
        await send({"type": "lifespan.shutdown.complete"})
        return
    await send({"type": "http.response.start", "status": 204, "headers": []})
    await send({"type": "http.response.body", "body": b""})


LIFESPAN: list[str] = []


def _server() -> cli.YieldingServer:
    """Router server on a free loopback port, with a lifespan that its startup starts."""
    config = uvicorn.Config(
        _no_content, host="127.0.0.1", port=0, lifespan="on", log_level="warning"
    )
    config.load()
    server = cli.YieldingServer(config)
    server.lifespan = config.lifespan_class(config)
    return server


async def _refused(port: int) -> bool:
    try:
        _, writer = await asyncio.open_connection("127.0.0.1", port)
    except ConnectionRefusedError:
        return True
    writer.close()
    return False


def _uvloop() -> asyncio.AbstractEventLoop:
    uvloop = pytest.importorskip("uvloop")
    return uvloop.new_event_loop()


LOOPS = [
    pytest.param("asyncio", id="asyncio"),
    pytest.param(("asyncio", {"loop_factory": _uvloop}), id="uvloop"),
]


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", LOOPS)
async def test_router_server_listens_from_extra_listeners():
    server = _server()
    await server.startup()
    ports = {each.sockets[0].getsockname()[1] for each in server.servers}
    port = next(iter(ports))
    # More connections than listeners, so that the extra listeners serve some on either loop.
    statuses = await asyncio.gather(*(_get(port) for _ in range(4 * ACCEPT_LISTENERS)))
    await server.shutdown()

    assert len(server.servers) == ACCEPT_LISTENERS
    assert len(ports) == 1
    assert all(status.startswith(b"HTTP/1.1 204") for status in statuses)
    assert await _refused(port)


async def _get(port: int) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"GET / HTTP/1.1\r\nHost: router\r\nConnection: close\r\n\r\n")
    status = await reader.readline()
    writer.close()
    return status


@pytest.mark.anyio
async def test_failed_extra_listener_stops_startup(monkeypatch):
    ports: list[int] = []

    async def fail(servers, *_, **__) -> list:
        ports.append(servers[0].sockets[0].getsockname()[1])
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(cli, "add_listeners", fail)
    LIFESPAN.clear()
    server = _server()

    with pytest.raises(SystemExit) as stopped:
        await server.startup()

    assert stopped.value.code == STARTUP_FAILURE
    assert LIFESPAN == ["lifespan.shutdown"]
    assert await _refused(ports[0])


@pytest.mark.anyio
async def test_failed_listener_closes_the_added_ones(monkeypatch):
    sock = socket.create_server(("127.0.0.1", 0))
    loop = asyncio.get_running_loop()
    base = await loop.create_server(asyncio.Protocol, sock=sock)
    create_server = loop.create_server
    added: list[asyncio.Server] = []

    async def fail_third(*args, **kwargs) -> asyncio.Server:
        if len(added) == 2:
            raise OSError(errno.EMFILE, "Too many open files")
        added.append(await create_server(*args, **kwargs))
        return added[-1]

    monkeypatch.setattr(loop, "create_server", fail_third)
    with pytest.raises(OSError, match="Too many open files"):
        await add_listeners([base], asyncio.Protocol, backlog=8)
    base.close()

    assert [server.is_serving() for server in added] == [False, False]
