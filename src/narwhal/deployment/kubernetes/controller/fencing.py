"""Fencing of the controller writes on its Lease."""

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
    """Lease that the controller holds to act as leader."""

    @property
    def owned(self) -> bool:
        """Whether the controller held the Lease at its last claim or renewal."""
        ...

    def valid(self) -> bool:
        """Whether the controller holds the Lease and may still act on it."""
        ...

    def claim(self) -> bool:
        """Take the Lease when it is free, expired or already held by the controller."""
        ...

    def renew(self) -> bool:
        """Extend the Lease held by the controller."""
        ...


class LeaseLost(BaseException):
    """Write refused after the controller lost its Lease."""

    pass


class FencedTransport(httpx2.BaseTransport):
    """HTTP transport that refuses writes once the controller Lease is lost."""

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
        """Send a request, and refuse every method except GET without a valid Lease."""
        if request.method != "GET" and not self._allowed():
            log.error("%s %s refused: the controller Lease is lost", request.method, request.url)
            self._lost()
            raise LeaseLost(f"{request.method} {request.url.path}: the controller Lease is lost")
        return self._inner.handle_request(request)

    def close(self) -> None:
        """Close the inner transport."""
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
    """API client whose writes need a valid controller Lease."""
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
    """Cluster that reads through one client and writes through the fenced client."""

    def __init__(self, client: ApiClient, writer: ApiClient) -> None:
        super().__init__(client)
        self.writer = writer

    def create(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create an object and return it as stored."""
        return self.writer.create(kind, obj)

    def apply(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create or update an object with server-side apply."""
        return self.writer.apply(kind, obj, force=True)

    def patch(
        self, kind: Kind, name: str, operations: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Apply JSON patch operations to an object."""
        return self.writer.patch(kind, name, operations)

    def delete(self, kind: Kind, name: str, *, uid: str | None = None) -> bool:
        """Delete an object in the background and return whether one was deleted."""
        return self.writer.delete(kind, name, propagation=kubernetes_objects.BACKGROUND, uid=uid)
