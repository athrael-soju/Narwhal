"""Which engine endpoints may receive the engine credential."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from functools import partial
from typing import Any

import httpx

Trace = Callable[[str, dict[str, Any]], Awaitable[None]]
# Reads the live process start of the engine at a base URL, with no credential.
ProcessRead = Callable[[str], Awaitable[float]]
# The `httpx` trace event that follows a new TCP connection, before a request goes on it.
CONNECTED = "connection.connect_tcp.complete"
DEFAULT_PORTS = {"http": 80, "https": 443}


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


async def check_process(url: str, trust: EngineTrust, process_start: ProcessRead) -> None:
    """Raise `httpx.ConnectError` unless the engine at `url` runs the process `trust` holds."""
    try:
        live = await process_start(url)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        raise httpx.ConnectError(
            f"{url}: engine identity unreadable, so the connection carries no credential: {detail}"
        ) from exc
    trusted = trust.start(url)
    if trusted is None or live != trusted:
        raise httpx.ConnectError(
            f"{url}: engine process started at {live}, not the {trust.held} one, so the "
            "connection carries no credential"
        )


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

    # The process start that a trusted endpoint must run, as a connection refusal names it.
    held = "attested"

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


def _place(url: httpx.URL) -> tuple[str, str, int | None, str]:
    port = url.port or DEFAULT_PORTS.get(url.scheme)
    return url.scheme, url.host, port, url.path.rstrip("/")


class FirstStartTrust(EngineTrust):
    """Trust each engine of a tool run for the process start that the first check of it reads.

    Each new connection to one of the engines reads the engine's process start with no
    credential before a request goes on it. The connection goes on only while that start is the
    first one read. A refused connection keeps the first start, so a later process at the
    address never gets the credential.
    """

    held = "first checked"

    def __init__(self, urls: Iterable[str], process_start: ProcessRead) -> None:
        super().__init__(attested=True)
        self._engines = {endpoint(url): _place(httpx.URL(url)) for url in urls}
        self._read = process_start

    def allows(self, url: str) -> bool:
        return endpoint(url) in self._engines

    def revoke(self, url: str) -> None:
        """Keep the first start of the engine at `url`."""

    async def process_start(self, url: str) -> float:
        """Read the live process start of the engine at `url`, and keep it if it is the first."""
        live = await self._read(url)
        self._starts.setdefault(endpoint(url), live)
        return live

    def engine(self, url: httpx.URL) -> str | None:
        """Return the base URL of the engine that serves `url`, or None for another server."""
        scheme, host, port, path = _place(url)
        for base, (b_scheme, b_host, b_port, b_path) in self._engines.items():
            if (scheme, host, port) == (b_scheme, b_host, b_port) and (
                path == b_path or path.startswith(b_path + "/")
            ):
                return base
        return None

    def check(self, request: httpx.Request) -> None:
        """Make each new connection that `request` opens to an engine pass the check first."""
        base = self.engine(request.url)
        if base is None:
            return
        check = on_connect(partial(check_process, base, self, self.process_start))
        previous: Trace | None = request.extensions.get("trace")

        async def trace(event: str, info: dict[str, Any]) -> None:
            if previous is not None:
                await previous(event, info)
            await check(event, info)

        # A copy, because a request rebuilt for another engine can share the mapping.
        request.extensions = {**request.extensions, "trace": trace}

    def hooks(self) -> dict[str, list[Callable[[httpx.Request], Awaitable[None]]]]:
        """Return `httpx` client event hooks that apply `check` to each request."""

        async def hook(request: httpx.Request) -> None:
            self.check(request)

        return {"request": [hook]}

    def transport(self, inner: httpx.AsyncBaseTransport) -> httpx.AsyncBaseTransport:
        """Return a transport that applies `check` to each request it sends through `inner`."""
        return _CheckedTransport(inner, self)


class _CheckedTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport, trust: FirstStartTrust) -> None:
        self.inner = inner
        self.trust = trust

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.trust.check(request)
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()
