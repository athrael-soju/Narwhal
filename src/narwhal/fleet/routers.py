"""HTTP client that follows the router in control of a fleet across a router pair."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Mapping, Sequence
from types import TracebackType
from typing import Any

import httpx

STATE_PATH = "/narwhal/state"


class NoController(httpx.HTTPError):
    """Error for a fleet in which no router holds control."""

    pass


class RouterClient:
    """Client of the routers of a fleet, which sends each request to the router in control."""

    def __init__(
        self,
        urls: Sequence[str],
        *,
        timeout_s: float,
        transport: httpx.AsyncBaseTransport | None = None,
        headers: dict[str, str] | None = None,
        retry_s: float = 0.5,
        sockets: Mapping[str, str | os.PathLike[str]] | None = None,
    ) -> None:
        if not urls:
            raise ValueError("a router client needs at least one router URL")
        self.urls = tuple(url.rstrip("/") for url in urls)
        reached = {url.rstrip("/"): os.fspath(path) for url, path in (sockets or {}).items()}
        if unknown := sorted(set(reached) - set(self.urls)):
            raise ValueError(f"a socket reaches no router of the client: {', '.join(unknown)}")
        self._retry_s = retry_s
        self._current = 0
        mounts: dict[str, httpx.AsyncBaseTransport | None] = {
            _origin(url): httpx.AsyncHTTPTransport(uds=path) for url, path in reached.items()
        }
        self._client = httpx.AsyncClient(
            timeout=timeout_s,
            transport=transport,
            headers=headers or {},
            mounts=mounts or None,
            trust_env=not mounts,
        )

    async def __aenter__(self) -> RouterClient:
        await self._client.__aenter__()
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._client.__aexit__(kind, error, traceback)

    @property
    def url(self) -> str:
        """URL of the router that answered last."""
        return self.urls[self._current]

    async def read(self, path: str, deadline: float) -> httpx.Response:
        """Response of the first router that does not answer 503, retried until the deadline."""
        while True:
            refused: httpx.Response | None = None
            failure: httpx.HTTPError | None = None
            for tried, index in enumerate(self._order()):
                share = (deadline - time.monotonic()) / (len(self.urls) - tried)
                timeout = max(share, 0.05)
                try:
                    response = await self._client.get(self.urls[index] + path, timeout=timeout)
                except httpx.HTTPError as exc:
                    failure = exc
                    continue
                if response.status_code != 503:
                    self._current = index
                    return response
                refused = response
            if refused is None:
                raise failure or httpx.TransportError("no router answered")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return refused
            await asyncio.sleep(min(self._retry_s, remaining))

    async def get(self, path: str, timeout_s: float) -> httpx.Response:
        """Response of the current router to a GET."""
        return await self._client.get(self.url + path, timeout=timeout_s)

    async def each(self, path: str, timeout_s: float) -> list[tuple[str, httpx.Response | None]]:
        """Response of every router to a GET, with None for a router that did not answer."""

        async def one(url: str) -> tuple[str, httpx.Response | None]:
            try:
                return url, await self._client.get(url + path, timeout=timeout_s)
            except httpx.HTTPError:
                return url, None

        return list(await asyncio.gather(*(one(url) for url in self.urls)))

    async def act(self, method: str, path: str, deadline: float, **kwargs: Any) -> httpx.Response:
        """Send a request to the router that controls the fleet."""
        if len(self.urls) > 1:
            response = await self.read(STATE_PATH, deadline)
            if response.status_code == 503:
                raise NoController(f"no router controls the fleet: {refusal(response)}")
            if response.status_code != 200:
                raise NoController(
                    f"router {self.url} answered {STATE_PATH} with HTTP {response.status_code}"
                )
        return await self._client.request(method, self.url + path, **kwargs)

    def _order(self) -> list[int]:
        """Router indexes in the order to try, starting at the current router."""
        count = len(self.urls)
        return [(self._current + step) % count for step in range(count)]


def _origin(url: str) -> str:
    """Scheme, host and port of a URL."""
    parsed = httpx.URL(url)
    port = f":{parsed.port}" if parsed.port is not None else ""
    host = f"[{parsed.host}]" if ":" in parsed.host else parsed.host
    return f"{parsed.scheme}://{host}{port}"


def refusal(response: httpx.Response) -> str:
    """Status and error message of a router response that refused a request."""
    try:
        error = response.json()["error"]
        message, reason = error["message"], error.get("reason")
    except (ValueError, LookupError, TypeError):
        return f"HTTP {response.status_code}"
    return f"HTTP {response.status_code}: {message}" + (f" ({reason})" if reason else "")
