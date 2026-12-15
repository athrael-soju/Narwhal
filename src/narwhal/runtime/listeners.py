"""Extra listeners of the router, and bind checks for the router's and engines' addresses."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Callable
from ssl import SSLContext

import uvicorn

# The libuv bundled with uvloop accepts one connection per listener in each event loop turn.
# Under load a router turn takes 20 to 30 ms, so with one listener a burst of new connections
# would wait seconds before the router read them.
ACCEPT_LISTENERS = 16
"""Listeners that serve each of the router's listening sockets, each on its own descriptor."""


async def add_listeners(
    servers: list[asyncio.Server],
    protocol_factory: Callable[[], asyncio.Protocol],
    *,
    backlog: int,
    ssl: SSLContext | None = None,
    count: int = ACCEPT_LISTENERS,
) -> list[asyncio.Server]:
    """Start listeners on duplicates of each listening socket, so that `count` serve each one."""
    loop = asyncio.get_running_loop()
    added: list[asyncio.Server] = []
    socks = [sock for server in servers for sock in server.sockets for _ in range(count - 1)]
    try:
        for sock in socks:
            dup = sock.dup()
            try:
                server = await loop.create_server(
                    protocol_factory, sock=dup, backlog=backlog, ssl=ssl
                )
            except BaseException:
                dup.close()
                raise
            added.append(server)
    except BaseException:
        for each in added:
            each.close()
        raise
    return added


def check_http_bind(host: str, port: int) -> None:
    """Bind and release the router's HTTP address on the event loop used by uvicorn."""

    async def check() -> None:
        server = await asyncio.get_running_loop().create_server(asyncio.Protocol, host, port)
        server.close()
        await server.wait_closed()

    factory = uvicorn.Config(app="").get_loop_factory()
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(check())


def check_engine_bind(host: str, port: int, *, dual_stack: bool = False) -> None:
    """Bind and release the listen address of an engine to prove that it is free."""
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        family = socket.AF_INET
    else:
        family = socket.AF_INET6
    with socket.socket(family, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if dual_stack and family == socket.AF_INET6:
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        listener.bind((host, port))
        listener.listen(1)
