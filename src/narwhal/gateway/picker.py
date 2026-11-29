"""Pick the router that holds the router Lease, and only that router.

A router pair on Kubernetes elects its primary through a `coordination.k8s.io` Lease whose
`holderIdentity` is `<router id>:<process id>`, and each router's `--router-id` is its pod's
name. The picker answers with the holder pod's address while all of these hold:

- The Lease names a holder, and the picker saw this version of it written less than the
  Lease's `leaseDurationSeconds`, less the safety margin and `EVENT_DELAY_S`, ago on the
  picker's own monotonic clock. The holder renews every second by default and fences itself
  the duration less the margin after it sent its last renewal. The picker hears a renewal
  after the holder sent it, so it stops picking a holder that stopped renewing before the
  holder fences while the renewal took less than `EVENT_DELAY_S` to reach it. A version the
  picker only read, when it starts or after its watch expired, counts once the holder renews
  it.
- The holder's pod is Ready, is not being deleted and has an address, and its router container
  runs.
- That router container is the one that ran when the picker first saw this holder at this
  epoch. A router container that restarts comes back as a new process and a standby of the
  other router, while the Lease still names the old process until the other router takes over.

Otherwise the picker picks nothing and names why, and the gateway answers 503. It never picks
the other router.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..runtime.lease import DEFAULT_SAFETY_MARGIN_S

# The container of a router pod that runs the router.
ROUTER_CONTAINER = "router"
# The time a renewal may take from the holder sending it to the picker hearing it, through the
# API server's write and the watch, that the picker allows for before the holder fences.
EVENT_DELAY_S = 0.5

# Why no router was picked: the `reason` label of the no-router counter.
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
    """One version of the Lease, and when the picker saw it written, or None if it only read it."""

    uid: str
    version: str
    holder: str
    epoch: int
    duration_s: float
    written_at: float | None

    @property
    def pod(self) -> str:
        """The holder's pod: its router id, before the process id."""
        return self.holder.rpartition(":")[0] or self.holder

    @property
    def term(self) -> tuple[str, str, int]:
        """The holder's term: the Lease object, the holder and the epoch it holds."""
        return (self.uid, self.holder, self.epoch)


@dataclass(frozen=True)
class PodView:
    """What the picker needs of one router pod."""

    endpoint: str
    ready: bool
    container: str


@dataclass(frozen=True)
class Pick:
    """The picked router and its `ip:port`, or the reason no router was picked."""

    router: str
    endpoint: str = ""
    reason: str = ""


def endpoint(address: str, port: int) -> str:
    """`ip:port`, with an IPv6 address in brackets."""
    return f"[{address}]:{port}" if ":" in address else f"{address}:{port}"


def pod_view(pod: Mapping[str, Any], port: int) -> PodView:
    """A router pod as the picker sees it. A pod that is being deleted is not ready."""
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
    """The router pair's Lease and pods as last observed, and the picks made from them.

    The watches call `observe_lease` and `observe_pod` from their threads, and the gateway's
    streams call `pick`; one lock orders them, and none blocks.
    """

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
        # The holder's term, and its router container when the picker first saw it ready then.
        self._bound: tuple[tuple[str, str, int], str] | None = None
        self.picks: Counter[str] = Counter()
        self.refusals: Counter[str] = Counter()
        self.lease_changes = 0
        self.held = 0

    def stale_after(self, duration_s: float) -> float:
        """Seconds after the picker saw a renewal of a Lease of `duration_s` that it stops
        picking the holder, which then may fence."""
        return duration_s - self.safety_margin_s - EVENT_DELAY_S

    @property
    def synced(self) -> bool:
        """Whether the picker has read the Lease and every router pod at least once."""
        with self._lock:
            return self._lease_read and all(name in self._pods for name in self.pods)

    def observe_lease(self, lease: Mapping[str, Any] | None, *, written: bool) -> None:
        """Take the Lease as read (`written` False) or as a watch saw it written, or None when
        it does not exist."""
        with self._lock:
            now = self._clock()
            old = self._lease
            if lease is None:
                new = None
            else:
                new = lease_view(lease, now if written else None)
                if old is not None and (old.uid, old.version) == (new.uid, new.version):
                    # A version the picker already holds was written when it first saw it.
                    self._lease_read = True
                    return
            if self._lease_read and (old and old.term) != (new and new.term):
                self.lease_changes += 1
            self._lease = new
            self._lease_read = True
            self._bind()

    def observe_pod(self, name: str, pod: Mapping[str, Any] | None) -> None:
        """Take a router pod as read or watched, or None when it does not exist."""
        if name not in self.pods:
            raise ValueError(f"{name} is not a router pod the picker follows")
        with self._lock:
            self._pods[name] = None if pod is None else pod_view(pod, self.port)
            self._bind()

    def _bind(self) -> None:
        """Record the holder's router container the first time it is ready in its term."""
        lease = self._lease
        if lease is None or not lease.holder:
            return
        if self._bound is not None and self._bound[0] == lease.term:
            return
        pod = self._pods.get(lease.pod)
        if pod is not None and pod.ready:
            self._bound = (lease.term, pod.container)

    def pick(self, subset: Collection[str] | None = None, *, count: bool = True) -> Pick:
        """The holder's endpoint, or why there is none. `subset` is the gateway's list of
        `ip:port` endpoints the pick must come from, when it sends one. A pick with `count`
        False is a look that the metrics do not count, as a held request takes while it waits."""
        with self._lock:
            found = self._choose(subset)
            if count:
                self._count(found)
            return found

    def record(self, found: Pick, *, held: bool = False) -> None:
        """Count a pick made with `count` False, and whether its request was held."""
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
        """Picks by router, refusals by reason, Lease changes and held requests, for the
        metrics."""
        with self._lock:
            return dict(self.picks), dict(self.refusals), self.lease_changes, self.held
