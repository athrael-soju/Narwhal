"""Which engine endpoints may receive the engine credential."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import httpx

Trace = Callable[[str, dict[str, Any]], Awaitable[None]]
# The `httpx` trace event that follows a new TCP connection, before a request goes on it.
CONNECTED = "connection.connect_tcp.complete"


def on_connect(check: Callable[[], Awaitable[None]]) -> Trace:
    """Return an `httpx` trace that runs `check` on each new connection before its request.

    An error of `check` closes the connection and fails the request.
    """

    async def trace(event: str, info: dict[str, Any]) -> None:
        if event != CONNECTED:
            return
        try:
            await check()
        except BaseException:
            await info["return_value"].aclose()
            raise

    return trace


def connection_hooks(
    check: Callable[[], Awaitable[None]],
) -> dict[str, list[Callable[[httpx.Request], Awaitable[None]]]]:
    """Return `httpx` client event hooks under which each new connection passes `check` first."""
    trace = on_connect(check)

    async def hook(request: httpx.Request) -> None:
        request.extensions["trace"] = trace

    return {"request": [hook]}


def endpoint(url: str) -> str:
    """Return the key under which an engine base URL is trusted."""
    return url.rstrip("/")


class EngineTrust:
    """The engine base URLs the router sends its engine credential to.

    On a fleet with an engine contract, the router trusts an endpoint once its attestation
    verifies, for the process start that it attested. The trust ends when the router sees that
    process end, or sees another start in its place. A fleet without a contract has no
    attestation to verify. The router trusts the engines that its configuration names for as
    long as they are members.
    """

    def __init__(self, *, attested: bool, configured: Iterable[str] = ()) -> None:
        self.attested = attested
        self._starts: dict[str, float | None] = {}
        for url in configured:
            self.configure(url)

    def configure(self, url: str) -> None:
        """Trust a member that the fleet's configuration or saved membership names.

        Use it when the fleet has no contract to attest the member against.
        """
        if not self.attested:
            self._starts[endpoint(url)] = None

    def allows(self, url: str) -> bool:
        return endpoint(url) in self._starts

    def start(self, url: str) -> float | None:
        """Return the process start the endpoint's trust was granted for, or None."""
        return self._starts.get(endpoint(url))

    def grant(self, url: str, process_start: float) -> None:
        """Trust the endpoint after its attestation verified for `process_start`."""
        self._starts[endpoint(url)] = process_start

    def revoke(self, url: str) -> None:
        """Stop trusting an attested endpoint until its attestation verifies again."""
        if self.attested:
            self._starts.pop(endpoint(url), None)

    def observe(self, url: str, process_start: float) -> bool:
        """Revoke the trust of the endpoint when it runs another process.

        Return whether the trust holds.
        """
        key = endpoint(url)
        if self.attested and key in self._starts and self._starts[key] != process_start:
            del self._starts[key]
        return key in self._starts

    def forget(self, url: str) -> None:
        """Drop an endpoint that left the fleet, on any fleet."""
        self._starts.pop(endpoint(url), None)
