"""Tests for the event loop of the router's HTTP server."""

from __future__ import annotations

import asyncio
import socket
import time

import uvicorn

from narwhal.runtime.listeners import ROUTER_LOOP

PENDING = 50


def test_router_loop_accepts_pending_connections_in_one_turn():
    turns: list[int] = []
    made: list[int] = []

    def busy() -> None:
        # Each turn holds the loop for 5 ms, as the router's work does under load.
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
        server = await asyncio.get_running_loop().create_server(Count, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        clients = [socket.create_connection(("127.0.0.1", port)) for _ in range(PENDING)]
        asyncio.get_running_loop().call_soon(busy)
        await done.wait()
        for client in clients:
            client.close()
        server.close()

    done = asyncio.Event()
    factory = uvicorn.Config(app="", loop=ROUTER_LOOP).get_loop_factory()
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(accept())

    assert max(made) - min(made) <= 1
