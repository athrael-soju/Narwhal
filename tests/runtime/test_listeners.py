"""Tests for the extra listeners on the router's listening socket."""

from __future__ import annotations

import asyncio
import errno
import socket
import time

import pytest

from narwhal.runtime.listeners import add_listeners

PENDING = 48


def _accept_turns(extra: bool) -> list[int]:
    """Loop turn in which each of PENDING waiting connections is accepted, on a busy uvloop."""
    turns: list[int] = []
    made: list[int] = []

    def busy() -> None:
        # Each turn holds the loop for 5 ms. Under load a router turn takes 25 to 30 ms.
        turns.append(len(turns))
        end = time.perf_counter() + 0.005
        while time.perf_counter() < end:
            pass
        asyncio.get_running_loop().call_soon(busy)

    class Count(asyncio.Protocol):
        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            made.append(len(turns))
            transport.close()
            if len(made) == PENDING:
                done.set()

    async def accept() -> None:
        loop = asyncio.get_running_loop()
        server = await loop.create_server(Count, "127.0.0.1", 0, backlog=PENDING)
        servers = [server]
        if extra:
            servers += await add_listeners([server], Count, backlog=PENDING)
        port = server.sockets[0].getsockname()[1]
        clients = [socket.create_connection(("127.0.0.1", port)) for _ in range(PENDING)]
        loop.call_soon(busy)
        await done.wait()
        for client in clients:
            client.close()
        for each in servers:
            each.close()

    done = asyncio.Event()
    uvloop = pytest.importorskip("uvloop")
    uvloop.run(accept())
    return made


def test_extra_listeners_accept_a_burst_in_few_turns():
    made = _accept_turns(extra=True)

    assert max(made) - min(made) <= 3


def test_one_uvloop_listener_accepts_one_connection_per_turn():
    made = _accept_turns(extra=False)

    # If this fails, uvloop accepts more than one connection per turn again, and the extra
    # listeners may no longer be needed.
    assert max(made) - min(made) >= PENDING - 1


@pytest.mark.anyio
async def test_failed_listener_closes_the_added_ones(monkeypatch):
    loop = asyncio.get_running_loop()
    base = await loop.create_server(asyncio.Protocol, sock=socket.create_server(("127.0.0.1", 0)))
    create_server = loop.create_server
    added: list[asyncio.Server] = []
    refused: list[socket.socket] = []

    async def fail_third(*args, sock: socket.socket, **kwargs) -> asyncio.Server:
        if len(added) == 2:
            refused.append(sock)
            raise OSError(errno.EMFILE, "Too many open files")
        added.append(await create_server(*args, sock=sock, **kwargs))
        return added[-1]

    monkeypatch.setattr(loop, "create_server", fail_third)
    with pytest.raises(OSError, match="Too many open files"):
        await add_listeners([base], asyncio.Protocol, backlog=8, count=4)
    base.close()

    assert [server.is_serving() for server in added] == [False, False]
    assert refused[0].fileno() == -1
