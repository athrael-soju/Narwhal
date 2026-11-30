"""Send requests to the router that controls a fleet.

A router pair has one router that holds the lease. The other router, and a router that lost the
lease, answer fleet-state reads with HTTP 503. A read therefore moves to the next router on a
503 and keeps the router that answers. An action goes to one router only: the router that
answered a state read just before it.

A router is called at its URL, or through a Unix socket that reaches it, such as the
workstation end of an SSH forward to its host. Either way the URL names the router.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Mapping, Sequence
from types import TracebackType
from typing import Any

import httpx

# The fleet-state read that names the router controlling the fleet before an action.
STATE_PATH = "/narwhal/state"


class NoController(httpx.HTTPError):
    """No router of the pair answered a fleet-state read before an action's read deadline."""


class RouterClient:
    """An HTTP client for the router, or the routers of a pair, of one fleet.

    `urls` lists each router's base URL. `read` and `act` take a path, not a URL. Use it as an
    async context manager.

    `sockets` gives, for a router's URL, the Unix socket to connect through in place of the
    URL's address. The request is the same either way: its URL and Host header stay the
    router's own, so results and errors name the router, not the socket.
    """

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
        # The index of the router that last answered a read with anything but HTTP 503.
        self._current = 0
        # httpx sends a request whose URL starts with the key of a mount through the transport
        # of that mount. A router with a socket therefore never has its own address connected to.
        mounts: dict[str, httpx.AsyncBaseTransport | None] = {
            _origin(url): httpx.AsyncHTTPTransport(uds=path) for url, path in reached.items()
        }
        self._client = httpx.AsyncClient(
            timeout=timeout_s,
            transport=transport,
            headers=headers or {},
            mounts=mounts or None,
            # The workstation's proxy settings do not apply to a fleet's routers.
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
        """Return the router that answered the last read, or the first router before any."""
        return self.urls[self._current]

    async def read(self, path: str, deadline: float) -> httpx.Response:
        """GET `path` from the router that controls the fleet, until `deadline` passes.

        Ask the last router that answered first, then each other router. A router that answers
        anything but HTTP 503 becomes the current router. While at least one router answers
        503, as a standby does and as both do during a takeover, repeat the round every
        `retry_s`. Return the last 503 at the deadline, and raise the last error when every
        router failed to answer.
        """
        while True:
            refused: httpx.Response | None = None
            failure: httpx.HTTPError | None = None
            for index in self._order():
                timeout = max(deadline - time.monotonic(), 0.05)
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

    async def each(self, path: str, timeout_s: float) -> list[tuple[str, httpx.Response | None]]:
        """GET `path` from every router, each within `timeout_s`.

        None stands for a router that does not answer.
        """

        async def one(url: str) -> tuple[str, httpx.Response | None]:
            try:
                return url, await self._client.get(url + path, timeout=timeout_s)
            except httpx.HTTPError:
                return url, None

        return list(await asyncio.gather(*(one(url) for url in self.urls)))

    async def act(self, method: str, path: str, deadline: float, **kwargs: Any) -> httpx.Response:
        """Send one action to the router that controls the fleet, and to no other router.

        With a pair, a state read first finds that router, since a takeover can have moved
        control since the earlier reads of the action. A router that loses control after that
        read refuses the action with HTTP 503. The caller reports the refusal, and the action is
        never repeated on the other router. Raise `NoController` when no router answers the
        read by `deadline`.
        """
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
        count = len(self.urls)
        return [(self._current + step) % count for step in range(count)]


def _origin(url: str) -> str:
    """Return the scheme, host and port of `url`, as the key httpx matches a request's URL by."""
    parsed = httpx.URL(url)
    port = f":{parsed.port}" if parsed.port is not None else ""
    host = f"[{parsed.host}]" if ":" in parsed.host else parsed.host
    return f"{parsed.scheme}://{host}{port}"


def refusal(response: httpx.Response) -> str:
    """Describe a fleet-state refusal with the message and reason the router gives."""
    try:
        error = response.json()["error"]
        message, reason = error["message"], error.get("reason")
    except (ValueError, LookupError, TypeError):
        return f"HTTP {response.status_code}"
    return f"HTTP {response.status_code}: {message}" + (f" ({reason})" if reason else "")
