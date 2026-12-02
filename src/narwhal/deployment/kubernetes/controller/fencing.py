"""The controller Lease and the transport that refuses writes once it is lost."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

import httpx2

from narwhal.runtime import kubernetes_api
from narwhal.runtime.kubernetes_api import (
    ApiClient,
    Kind,
)

from .. import cluster as cluster_client
from .. import objects as kubernetes_objects
from .log import log


class Leadership(Protocol):
    """What the controller needs of its Lease: `KubernetesLease`."""

    @property
    def owned(self) -> bool:
        """Return whether this controller holds the Lease."""

    def valid(self) -> bool:
        """Return whether the held Lease is still within its renew deadline."""

    def claim(self) -> bool:
        """Try to take the Lease; return whether this controller holds it."""

    def renew(self) -> bool:
        """Renew the held Lease; return whether it was renewed."""


class LeaseLost(BaseException):
    """A write the fence refused."""


class FencedTransport(httpx2.BaseTransport):
    """A transport that sends a request that writes only while `allowed()` holds.

    `allowed()` is checked as each attempt is sent, retries included.
    """

    def __init__(
        self,
        inner: httpx2.BaseTransport,
        allowed: Callable[[], bool],
        lost: Callable[[], Any],
    ) -> None:
        self._inner = inner
        self._allowed = allowed
        self._lost = lost

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        """Send `request`, refusing every write once the Lease is lost."""
        if request.method != "GET" and not self._allowed():
            log.error("%s %s refused: the controller Lease is lost", request.method, request.url)
            self._lost()
            raise LeaseLost(f"{request.method} {request.url.path}: the controller Lease is lost")
        return self._inner.handle_request(request)

    def close(self) -> None:
        """Close the wrapped transport."""
        self._inner.close()

    def __deepcopy__(self, memo: dict[int, Any]) -> FencedTransport:
        return self


def fenced_client(
    connection: kubernetes_api.Connection,
    lease: Leadership,
    *,
    timeout_s: float,
    lost: Callable[[], Any],
    transport: httpx2.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> ApiClient:
    """Return an API client, as the controller's field manager, whose writes the Lease fences."""
    inner = transport or httpx2.HTTPTransport(
        verify=connection.ssl_context if connection.ssl_context is not None else True,
        trust_env=False,
    )
    return ApiClient(
        connection,
        field_manager=kubernetes_objects.MANAGER,
        timeout_s=timeout_s,
        transport=FencedTransport(inner, lambda: lease.valid(), lost),
        sleep=sleep,
    )


class FencedCluster(cluster_client.ApiCluster):
    """The target's cluster, reading through `client` and writing through `writer`."""

    def __init__(self, client: ApiClient, writer: ApiClient) -> None:
        super().__init__(client)
        self.writer = writer

    def create(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create `obj` through the fenced writer."""
        return self.writer.create(kind, obj)

    def apply(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Server-side apply `obj` through the fenced writer, forcing ownership."""
        return self.writer.apply(kind, obj, force=True)

    def patch(
        self, kind: Kind, name: str, operations: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Patch object `name` through the fenced writer."""
        return self.writer.patch(kind, name, operations)

    def delete(self, kind: Kind, name: str, *, uid: str | None = None) -> bool:
        """Delete object `name` through the fenced writer, in the background."""
        return self.writer.delete(kind, name, propagation=kubernetes_objects.BACKGROUND, uid=uid)
