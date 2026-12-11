"""Checks that an engine process is the trusted one before a connection carries the engine key."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from functools import partial
from typing import Any

import httpx

from .wire import local_failure

Trace = Callable[[str, dict[str, Any]], Awaitable[None]]
ProcessRead = Callable[[str], Awaitable[float]]
CONNECTED = "connection.connect_tcp.complete"
DEFAULT_PORTS = {"http": 80, "https": 443}


def on_connect(check: Callable[[], Awaitable[None]]) -> Trace:
    """Trace callback that runs a check on each new TCP connection and closes it on failure."""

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
    """Event hooks that run a check on each new connection."""
    trace = on_connect(check)

    async def hook(request: httpx.Request) -> None:
        request.extensions["trace"] = trace

    return {"request": [hook]}


async def check_process(url: str, trust: EngineTrust, process_start: ProcessRead) -> None:
    """Refuse a connection unless the engine process is the one trusted for its URL."""
    try:
        live = await process_start(url)
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
        # A local error goes out as a failed connection that keeps its cause, so the caller can
        # tell that the router, not the engine, failed. Other operating system errors pass on.
        if isinstance(exc, OSError) and not local_failure(exc):
            raise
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
    """Engine URL without a trailing slash."""
    return url.rstrip("/")


class EngineTrust:
    """Process start times of the engines trusted with the engine key."""

    held = "attested"

    def __init__(self, *, attested: bool, configured: Iterable[str] = ()) -> None:
        self.attested = attested
        self._starts: dict[str, float | None] = {}
        for url in configured:
            self.configure(url)

    def configure(self, url: str) -> None:
        """Trust a configured engine when the fleet runs without attestation."""
        if not self.attested:
            self._starts[endpoint(url)] = None

    def allows(self, url: str) -> bool:
        """Whether an engine may receive the engine key."""
        return endpoint(url) in self._starts

    def start(self, url: str) -> float | None:
        """Process start time trusted for an engine."""
        return self._starts.get(endpoint(url))

    def grant(self, url: str, process_start: float) -> None:
        """Trust the process of an engine that started at a time."""
        self._starts[endpoint(url)] = process_start

    def revoke(self, url: str) -> None:
        """Withdraw the trust of an attested engine."""
        if self.attested:
            self._starts.pop(endpoint(url), None)

    def observe(self, url: str, process_start: float) -> bool:
        """Withdraw trust when an attested engine restarted, and return whether it stays trusted."""
        key = endpoint(url)
        if self.attested and key in self._starts and self._starts[key] != process_start:
            del self._starts[key]
        return key in self._starts

    def forget(self, url: str) -> None:
        """Remove an engine from the trust records."""
        self._starts.pop(endpoint(url), None)


def _place(url: httpx.URL) -> tuple[str, str, int | None, str]:
    port = url.port or DEFAULT_PORTS.get(url.scheme)
    return url.scheme, url.host, port, url.path.rstrip("/")


class FirstStartTrust(EngineTrust):
    """Trust in the first process start read from each configured engine."""

    held = "first checked"

    def __init__(self, urls: Iterable[str], process_start: ProcessRead) -> None:
        super().__init__(attested=True)
        self._engines = {endpoint(url): _place(httpx.URL(url)) for url in urls}
        self._read = process_start

    def allows(self, url: str) -> bool:
        """Whether a URL is a configured engine."""
        return endpoint(url) in self._engines

    def revoke(self, url: str) -> None:
        """Keep the first process start of an engine."""
        pass

    async def process_start(self, url: str) -> float:
        """Read the process start of an engine and trust the first value read."""
        live = await self._read(url)
        self._starts.setdefault(endpoint(url), live)
        return live

    def engine(self, url: httpx.URL) -> str | None:
        """Configured engine that a request URL belongs to."""
        scheme, host, port, path = _place(url)
        for base, (b_scheme, b_host, b_port, b_path) in self._engines.items():
            if (scheme, host, port) == (b_scheme, b_host, b_port) and (
                path == b_path or path.startswith(b_path + "/")
            ):
                return base
        return None

    def check(self, request: httpx.Request) -> None:
        """Attach the process check to a request for a configured engine."""
        base = self.engine(request.url)
        if base is None:
            return
        check = on_connect(partial(check_process, base, self, self.process_start))
        previous: Trace | None = request.extensions.get("trace")

        async def trace(event: str, info: dict[str, Any]) -> None:
            if previous is not None:
                await previous(event, info)
            await check(event, info)

        request.extensions = {**request.extensions, "trace": trace}

    def hooks(self) -> dict[str, list[Callable[[httpx.Request], Awaitable[None]]]]:
        """Event hooks that attach the process check to each request."""

        async def hook(request: httpx.Request) -> None:
            self.check(request)

        return {"request": [hook]}

    def transport(self, inner: httpx.AsyncBaseTransport) -> httpx.AsyncBaseTransport:
        """Transport that attaches the process check to each request."""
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
