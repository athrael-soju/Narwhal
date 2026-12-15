"""Bind checks for the listen addresses of the router and the engines."""

from __future__ import annotations

import asyncio
import ipaddress
import socket

import uvicorn

# uvloop 0.23 accepts one connection per event loop turn. Under load a router turn takes tens of
# milliseconds, so a burst of new connections waited seconds before the router read them.
ROUTER_LOOP = "asyncio"
"""Event loop of the router's HTTP server, as uvicorn names it."""


def check_http_bind(host: str, port: int, *, loop: str = "auto") -> None:
    """Bind and release an HTTP address on the event loop that uvicorn uses with `loop`."""

    async def check() -> None:
        server = await asyncio.get_running_loop().create_server(asyncio.Protocol, host, port)
        server.close()
        await server.wait_closed()

    factory = uvicorn.Config(app="", loop=loop).get_loop_factory()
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
