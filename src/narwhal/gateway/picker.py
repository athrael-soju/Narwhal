"""Choice of the router that holds the Lease and is ready to serve."""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..runtime.lease import DEFAULT_SAFETY_MARGIN_S, holder_router

ROUTER_CONTAINER = "router"
EVENT_DELAY_S = 0.5

NO_LEASE = "no_lease"
RELEASED = "released"
UNCONFIRMED = "lease_unconfirmed"
STALE = "lease_stale"
UNKNOWN_HOLDER = "holder_unknown"
NOT_READY = "holder_not_ready"
RESTARTED = "holder_restarted"
OUTSIDE_SUBSET = "holder_outside_subset"
REASONS = (
    NO_LEASE,
    RELEASED,
    UNCONFIRMED,
    STALE,
    UNKNOWN_HOLDER,
    NOT_READY,
    RESTARTED,
    OUTSIDE_SUBSET,
)


@dataclass(frozen=True)
class LeaseView:
    """Router Lease as last seen by the picker."""

    uid: str
    version: str
    holder: str
    epoch: int
    duration_s: float
    written_at: float | None

    @property
    def pod(self) -> str:
        """Name of the router pod that holds the Lease."""
        return holder_router(self.holder)

    @property
    def term(self) -> tuple[str, str, int]:
        """Identity of one holding of the Lease: object, holder and epoch."""
        return (self.uid, self.holder, self.epoch)


@dataclass(frozen=True)
class PodView:
    """Endpoint, readiness and router container of a router pod."""

    endpoint: str
    ready: bool
    container: str


@dataclass(frozen=True)
class Pick:
    """Router chosen for a request, or the reason none was chosen."""

    router: str
    endpoint: str = ""
    reason: str = ""


def endpoint(address: str, port: int) -> str:
    """Host and port of a pod address, with an IPv6 address in brackets."""
    return f"[{address}]:{port}" if ":" in address else f"{address}:{port}"


def pod_view(pod: Mapping[str, Any], port: int) -> PodView:
    """View of a router pod built from its Pod object."""
    metadata = pod.get("metadata") or {}
    status = pod.get("status") or {}
    address = str(status.get("podIP") or "")
    container = next(
        (
            str(item.get("containerID") or "")
            for item in status.get("containerStatuses") or []
            if item.get("name") == ROUTER_CONTAINER and "running" in (item.get("state") or {})
        ),
        "",
    )
    ready = (
        not metadata.get("deletionTimestamp")
        and status.get("phase") == "Running"
        and any(
            condition.get("type") == "Ready" and condition.get("status") == "True"
            for condition in status.get("conditions") or []
        )
    )
    found = endpoint(address, port) if address else ""
    return PodView(found, bool(ready and address and container), container)


def lease_view(lease: Mapping[str, Any], written_at: float | None) -> LeaseView:
    """View of the router Lease built from its Lease object."""
    metadata = lease.get("metadata") or {}
    spec = lease.get("spec") or {}
    holder = spec.get("holderIdentity") or ""
    epoch = spec.get("leaseTransitions") or 0
    duration = spec.get("leaseDurationSeconds") or 0
    if not isinstance(holder, str):
        holder = ""
    if not isinstance(epoch, int) or isinstance(epoch, bool):
        epoch = -1
    if not isinstance(duration, int | float) or isinstance(duration, bool) or duration < 0:
        duration = 0
    return LeaseView(
        str(metadata.get("uid") or ""),
        str(metadata.get("resourceVersion") or ""),
        holder,
        epoch,
        float(duration),
        written_at,
    )


class Picker:
    """Picker of the router that holds the Lease, fed by the Lease and pod watches."""

    def __init__(
        self,
        pods: Sequence[str],
        port: int,
        *,
        safety_margin_s: float = DEFAULT_SAFETY_MARGIN_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not pods or len(set(pods)) != len(pods):
            raise ValueError("the picker needs the distinct names of the router pods")
        if not 0 < port < 65536:
            raise ValueError(f"router port {port} is out of range")
        if not safety_margin_s >= 0:
            raise ValueError("the safety margin must be a non-negative number of seconds")
        self.pods = tuple(pods)
        self.port = port
        self.safety_margin_s = safety_margin_s
        self._clock = clock
        self._lock = threading.Lock()
        self._lease: LeaseView | None = None
        self._lease_read = False
        self._pods: dict[str, PodView | None] = {}
        self._bound: tuple[tuple[str, str, int], str] | None = None
        self.picks: Counter[str] = Counter()
        self.refusals: Counter[str] = Counter()
        self.lease_changes = 0
        self.held = 0

    def stale_after(self, duration_s: float) -> float:
        """Seconds after a Lease write at which the picker stops picking its holder."""
        return duration_s - self.safety_margin_s - EVENT_DELAY_S

    @property
    def synced(self) -> bool:
        """Whether the picker has read the Lease and every router pod."""
        with self._lock:
            return self._lease_read and all(name in self._pods for name in self.pods)

    def observe_lease(self, lease: Mapping[str, Any] | None, *, written: bool) -> None:
        """Record the Lease as read or as delivered by a watch event."""
        with self._lock:
            now = self._clock()
            old = self._lease
            if lease is None:
                new = None
            else:
                new = lease_view(lease, now if written else None)
                if old is not None and (old.uid, old.version) == (new.uid, new.version):
                    self._lease_read = True
                    return
            if self._lease_read and (old and old.term) != (new and new.term):
                self.lease_changes += 1
            self._lease = new
            self._lease_read = True
            self._bind()

    def observe_pod(self, name: str, pod: Mapping[str, Any] | None) -> None:
        """Record the current state of a router pod."""
        if name not in self.pods:
            raise ValueError(f"{name} is not a router pod the picker follows")
        with self._lock:
            self._pods[name] = None if pod is None else pod_view(pod, self.port)
            self._bind()

    def _bind(self) -> None:
        """Bind the Lease term to the router container that is ready when the term is first seen."""
        lease = self._lease
        if lease is None or not lease.holder:
            return
        if self._bound is not None and self._bound[0] == lease.term:
            return
        pod = self._pods.get(lease.pod)
        if pod is not None and pod.ready:
            self._bound = (lease.term, pod.container)

    def pick(self, subset: Collection[str] | None = None, *, count: bool = True) -> Pick:
        """Router for a request, or the reason no router can take it."""
        with self._lock:
            found = self._choose(subset)
            if count:
                self._count(found)
            return found

    def record(self, found: Pick, *, held: bool = False) -> None:
        """Count a pick or a refusal, and a request that was held."""
        with self._lock:
            self._count(found)
            if held:
                self.held += 1

    def _count(self, found: Pick) -> None:
        if found.reason:
            self.refusals[found.reason] += 1
        else:
            self.picks[found.router] += 1

    def _choose(self, subset: Collection[str] | None) -> Pick:
        lease = self._lease
        if lease is None:
            return Pick("", reason=NO_LEASE)
        if not lease.holder:
            return Pick("", reason=RELEASED)
        holder = lease.pod
        if lease.written_at is None:
            return Pick(holder, reason=UNCONFIRMED)
        if self._clock() - lease.written_at >= self.stale_after(lease.duration_s):
            return Pick(holder, reason=STALE)
        if holder not in self.pods:
            return Pick(holder, reason=UNKNOWN_HOLDER)
        pod = self._pods.get(holder)
        if pod is None or not pod.ready:
            return Pick(holder, reason=NOT_READY)
        self._bind()
        if self._bound is None or self._bound != (lease.term, pod.container):
            return Pick(holder, reason=RESTARTED)
        if subset is not None and pod.endpoint not in subset:
            return Pick(holder, reason=OUTSIDE_SUBSET)
        return Pick(holder, pod.endpoint)

    def counts(self) -> tuple[dict[str, int], dict[str, int], int, int]:
        """Picks by router, refusals by reason, Lease changes and held requests."""
        with self._lock:
            return dict(self.picks), dict(self.refusals), self.lease_changes, self.held
