"""Router lease held on a Kubernetes Lease object."""

from __future__ import annotations

import copy
import json
import logging
import math
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from ..contracts import API_GROUP
from . import kubernetes_api as k
from .lease import DEFAULT_SAFETY_MARGIN_S, FENCE_CLOCK, LeaseError, LeaseRecord

log = logging.getLogger("narwhal.kubernetes_lease")

FIELD_MANAGER = "narwhal-router"
BACKOFF = k.Backoff(base_s=0.1, cap_s=0.5, attempts=2)
# leaseDurationSeconds is an int32 in the Kubernetes API.
MAX_DURATION_S = 2**31 - 1
RELEASED = f"{API_GROUP}/released-by"
HELD = f"{API_GROUP}/held-engines"
STAMPS_KEPT = 32
_NAME = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")


class LeaseClient(Protocol):
    """Kubernetes API operations used by the lease."""

    def get(
        self, kind: k.Kind, name: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Object by name, or None when it does not exist."""
        ...

    def create(self, kind: k.Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create an object and return it as stored."""
        ...

    def replace(self, kind: k.Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Replace an object and return it as stored."""
        ...


@dataclass(frozen=True)
class _Seen:
    """Lease object as last observed, with the local time of the observation."""

    uid: str
    version: str
    holder: str
    epoch: int
    duration_s: float
    at: float
    stamp: str
    released_by: str


def check_settings(name: str, ttl_s: float, safety_margin_s: float) -> None:
    """Reject a Lease name, TTL or safety margin that a Kubernetes Lease cannot use."""
    if not isinstance(name, str) or len(name) > 253 or not _NAME.fullmatch(name):
        raise ValueError(f"Lease name {name!r} is not a DNS subdomain name")
    if not math.isfinite(ttl_s) or ttl_s <= 0 or ttl_s != int(ttl_s) or ttl_s > MAX_DURATION_S:
        raise ValueError("a Kubernetes Lease's ttl must be a whole positive number of seconds")
    if not math.isfinite(safety_margin_s) or not 0 < safety_margin_s < ttl_s:
        raise ValueError(
            "a Kubernetes Lease's safety margin must be positive and less than the ttl: it "
            "separates the holder's renew deadline from the lease duration"
        )


def held_engines(lease: Mapping[str, Any] | None) -> dict[str, str]:
    """Engines held out by the current lease holder, with the reason for each."""
    meta = (lease or {}).get("metadata") or {}
    spec = (lease or {}).get("spec") or {}
    raw = (meta.get("annotations") or {}).get(HELD)
    if not spec.get("holderIdentity") or not isinstance(raw, str):
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(value, dict) or value.get("epoch") != spec.get("leaseTransitions"):
        return {}
    engines = value.get("engines")
    if not isinstance(engines, dict):
        return {}
    return {str(iid): str(why) for iid, why in engines.items()}


def _micro_time(microseconds: int) -> str:
    seconds, fraction = divmod(microseconds, 1_000_000)
    stamp = datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{stamp}.{fraction:06d}Z"


class KubernetesLease:
    """Router lease stored in a Kubernetes Lease object."""

    cold_start = True

    def __init__(
        self,
        client: LeaseClient,
        name: str,
        holder: str,
        ttl_s: float,
        *,
        safety_margin_s: float = DEFAULT_SAFETY_MARGIN_S,
        wall_clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = FENCE_CLOCK,
    ) -> None:
        if not holder:
            raise ValueError("lease holder must not be empty")
        check_settings(name, ttl_s, safety_margin_s)
        self.name = name
        self.holder = holder
        self.ttl_s = float(ttl_s)
        self.safety_margin_s = safety_margin_s
        self.epoch = 0
        self._client = client
        self._wall_clock = wall_clock
        self._monotonic_clock = monotonic_clock
        self._lock = threading.Lock()
        self._owned = False
        self._valid_until = 0.0
        self._not_before = -math.inf
        self._object: dict[str, Any] = {}
        self._seen: _Seen | None = None
        self._released: tuple[str, str] | None = None
        self._stamp_us = 0
        self._stamps: OrderedDict[str, float] = OrderedDict()
        self.held: dict[str, str] = {}

    @classmethod
    def in_cluster(
        cls,
        name: str,
        holder: str,
        ttl_s: float,
        *,
        safety_margin_s: float = DEFAULT_SAFETY_MARGIN_S,
    ) -> KubernetesLease:
        """Lease that reaches the API server with the service account of the pod."""
        check_settings(name, ttl_s, safety_margin_s)
        connection = k.in_cluster()
        timeout_s = min(2.0, max(0.25, (ttl_s - safety_margin_s) / 2))
        client = k.ApiClient(
            connection, field_manager=FIELD_MANAGER, backoff=BACKOFF, timeout_s=timeout_s
        )
        return cls(client, name, holder, ttl_s, safety_margin_s=safety_margin_s)

    @property
    def owned(self) -> bool:
        """Whether this router held the lease at its last claim or renewal."""
        return self._owned

    def valid(self) -> bool:
        """Whether this router holds the lease and may still serve on it."""
        now = self._monotonic_clock()
        return self._owned and self._not_before <= now < self._valid_until

    def serving_delay(self) -> float:
        """Seconds until the lease of a previous holder has expired for certain."""
        if not self._owned:
            return 0.0
        return max(0.0, self._not_before - self._monotonic_clock())

    def read(self) -> LeaseRecord | None:
        """Lease record in the store, or None when the store holds no lease."""
        with self._lock:
            found = self._get()
            if found is None:
                return None
            _, seen = found
            observed = self._wall_clock() - (self._monotonic_clock() - seen.at)
            expires = observed + seen.duration_s if seen.holder else observed
            return LeaseRecord(seen.epoch, seen.holder, expires, observed)

    def _get(self) -> tuple[dict[str, Any], _Seen] | None:
        try:
            lease = self._client.get(k.LEASE, self.name)
        except (k.KubernetesError, ValueError) as exc:
            raise LeaseError(f"cannot read Lease {self.name}: {exc}") from exc
        return None if lease is None else (lease, self._observe(lease))

    def _observe(self, lease: Mapping[str, Any]) -> _Seen:
        meta = lease.get("metadata") or {}
        spec = lease.get("spec") or {}
        holder = spec.get("holderIdentity") or ""
        epoch = spec.get("leaseTransitions") or 0
        duration = spec.get("leaseDurationSeconds") or 0
        if not isinstance(holder, str):
            raise LeaseError(f"Lease {self.name} holds a holderIdentity that is not a string")
        for field, value in (("leaseTransitions", epoch), ("leaseDurationSeconds", duration)):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise LeaseError(f"Lease {self.name} holds an invalid {field}")
        version = (str(meta.get("uid") or ""), str(meta.get("resourceVersion") or ""))
        seen = self._seen
        if seen is not None and (seen.uid, seen.version) == version:
            return seen
        released_by = str((meta.get("annotations") or {}).get(RELEASED) or "")
        if (
            not holder
            and seen is not None
            and seen.uid == version[0]
            and seen.holder
            and seen.epoch == epoch
            and released_by == f"{epoch}/{seen.holder}"
        ):
            self._released = version
        self._seen = _Seen(
            *version,
            holder,
            epoch,
            max(float(duration), self.ttl_s),
            self._monotonic_clock(),
            str(spec.get("renewTime") or ""),
            released_by,
        )
        return self._seen

    def claim(self) -> bool:
        """Take the lease when it is free, expired or already held by this router."""
        with self._lock:
            try:
                return self._claim()
            except LeaseError:
                self._owned = False
                raise

    def _claim(self) -> bool:
        found = self._get()
        now = self._monotonic_clock()
        if found is None:
            longest = max(self.ttl_s, self._seen.duration_s if self._seen else 0.0)
            return self._create(not_before=now + longest)
        lease, seen = found
        if seen.holder == self.holder and seen.stamp in self._stamps:
            return self._take(lease, seen.epoch, not_before=self._stamps[seen.stamp])
        if (
            seen.duration_s > self.ttl_s
            and seen.holder
            and now - seen.at < seen.duration_s + self.safety_margin_s
        ):
            raise LeaseError(
                f"Lease {self.name} lasts {seen.duration_s:g}s, longer than this router's "
                f"--lease-ttl {self.ttl_s:g}; run both routers with the same --lease-ttl"
            )
        if seen.holder:
            if now - seen.at < seen.duration_s:
                self._owned = False
                return False
            return self._take(lease, seen.epoch + 1, not_before=-math.inf)
        if self._released == (seen.uid, seen.version):
            return self._take(lease, seen.epoch + 1, not_before=-math.inf)
        return self._take(lease, seen.epoch + 1, not_before=seen.at + seen.duration_s)

    def _create(self, *, not_before: float) -> bool:
        stamp = self._next_stamp(not_before)
        body = {
            "apiVersion": k.LEASE.api_version,
            "kind": k.LEASE.kind,
            "metadata": {"name": self.name},
            "spec": self._spec(1, stamp, acquired=True),
        }
        sent = self._monotonic_clock()
        try:
            written = self._client.create(k.LEASE, body)
        except k.Conflict:
            self._get()
            self._owned = False
            return False
        except k.OutcomeUnknown:
            found = self._confirm(stamp, 1)
            if found is None:
                self._owned = False
                return False
            written = found
        except (k.KubernetesError, ValueError) as exc:
            raise LeaseError(f"cannot create Lease {self.name}: {exc}") from exc
        self._hold(written, 1, sent, not_before)
        return True

    def _take(self, lease: Mapping[str, Any], epoch: int, *, not_before: float) -> bool:
        stamp = self._next_stamp(not_before)
        body = copy.deepcopy(dict(lease))
        annotations = (body.get("metadata") or {}).get("annotations")
        if isinstance(annotations, dict):
            annotations.pop(RELEASED, None)
        acquired = (body.get("spec") or {}).get("holderIdentity") != self.holder
        body["spec"] = {**(body.get("spec") or {}), **self._spec(epoch, stamp, acquired=acquired)}
        self._annotate(body, epoch)
        sent = self._monotonic_clock()
        try:
            written = self._client.replace(k.LEASE, body)
        except k.Conflict:
            self._get()
            self._owned = False
            return False
        except k.NotFound:
            self._owned = False
            return False
        except k.OutcomeUnknown:
            found = self._confirm(stamp, epoch)
            if found is None:
                self._owned = False
                return False
            written = found
        except (k.KubernetesError, ValueError) as exc:
            raise LeaseError(f"cannot claim Lease {self.name}: {exc}") from exc
        self._hold(written, epoch, sent, not_before)
        return True

    def renew(self) -> bool:
        """Extend the lease held by this router."""
        with self._lock:
            if not self._live():
                return False
            for _ in range(2):
                stamp = self._next_stamp(self._not_before)
                body = copy.deepcopy(self._object)
                body["spec"] = {
                    **(body.get("spec") or {}),
                    **self._spec(self.epoch, stamp, acquired=False),
                }
                self._annotate(body, self.epoch)
                sent = self._monotonic_clock()
                try:
                    written = self._client.replace(k.LEASE, body)
                except k.NotFound:
                    return self._lose("the Lease was deleted")
                except k.Conflict:
                    current = self._reread()
                    if current is None:
                        return self._live()
                    if not self._mine(current):
                        return self._lose("another router holds the Lease")
                    self._object = current
                    continue
                except k.OutcomeUnknown:
                    current = self._reread()
                    if current is None:
                        return self._live()
                    if not self._mine(current):
                        return self._lose("another router holds the Lease")
                    self._object = current
                    if (current.get("spec") or {}).get("renewTime") != stamp:
                        return self._live()
                    written = current
                except (k.KubernetesError, ValueError) as exc:
                    log.warning("Lease %s renewal failed: %s", self.name, exc)
                    return self._live()
                self._object = written
                self._valid_until = sent + self.ttl_s - self.safety_margin_s
                try:
                    self._observe(written)
                except LeaseError as exc:
                    log.warning("%s", exc)
                return True
            return self._live()

    def release(self) -> None:
        """Give up the lease so that another router can claim it at once."""
        with self._lock:
            if not self._owned:
                return
            self._owned = False
            self._valid_until = 0.0
            lease = self._object
            for _ in range(2):
                body = copy.deepcopy(lease)
                spec = body.setdefault("spec", {})
                spec["holderIdentity"] = ""
                spec["renewTime"] = self._next_stamp()
                annotations = body.setdefault("metadata", {}).setdefault("annotations", {})
                annotations[RELEASED] = f"{self.epoch}/{self.holder}"
                annotations.pop(HELD, None)
                try:
                    self._observe(self._client.replace(k.LEASE, body))
                    return
                except k.Conflict:
                    current = self._reread()
                    if current is None or not self._mine(current):
                        return
                    lease = current
                except (k.KubernetesError, ValueError, LeaseError) as exc:
                    log.warning("Lease %s release failed: %s", self.name, exc)
                    return

    def _spec(self, epoch: int, stamp: str, *, acquired: bool) -> dict[str, Any]:
        spec: dict[str, Any] = {
            "holderIdentity": self.holder,
            "leaseDurationSeconds": int(self.ttl_s),
            "leaseTransitions": epoch,
            "renewTime": stamp,
        }
        if acquired:
            spec["acquireTime"] = stamp
        return spec

    def _annotate(self, body: dict[str, Any], epoch: int) -> None:
        annotations = body.setdefault("metadata", {}).setdefault("annotations", {})
        if not isinstance(annotations, dict):
            return
        if self.held:
            annotations[HELD] = json.dumps(
                {"epoch": epoch, "engines": dict(self.held)}, sort_keys=True, separators=(",", ":")
            )
        else:
            annotations.pop(HELD, None)

    def _hold(self, written: dict[str, Any], epoch: int, sent: float, not_before: float) -> None:
        self._object = written
        self._observe(written)
        self.epoch = epoch
        self._valid_until = sent + self.ttl_s - self.safety_margin_s
        self._not_before = max(self._not_before, not_before)
        self._owned = True

    def _confirm(self, stamp: str, epoch: int) -> dict[str, Any] | None:
        """Lease object when a write with an unknown outcome did take effect, or None."""
        found = self._get()
        if found is None:
            return None
        current, _ = found
        spec = current.get("spec") or {}
        if (spec.get("holderIdentity"), spec.get("leaseTransitions"), spec.get("renewTime")) == (
            self.holder,
            epoch,
            stamp,
        ):
            return current
        return None

    def _reread(self) -> dict[str, Any] | None:
        try:
            found = self._get()
        except LeaseError as exc:
            log.warning("%s", exc)
            return None
        return None if found is None else found[0]

    def _mine(self, lease: Mapping[str, Any]) -> bool:
        """Whether a Lease object still names this router as the holder of its epoch."""
        uid = (self._object.get("metadata") or {}).get("uid")
        spec = lease.get("spec") or {}
        return (
            (lease.get("metadata") or {}).get("uid") == uid
            and spec.get("holderIdentity") == self.holder
            and (spec.get("leaseTransitions") or 0) == self.epoch
        )

    def _live(self) -> bool:
        if self._owned and self._monotonic_clock() < self._valid_until:
            return True
        self._owned = False
        return False

    def _lose(self, why: str) -> bool:
        log.error("Lease %s lost at epoch %d: %s", self.name, self.epoch, why)
        self._owned = False
        self._valid_until = 0.0
        return False

    def _next_stamp(self, not_before: float = -math.inf) -> str:
        self._stamp_us = max(int(self._wall_clock() * 1_000_000), self._stamp_us + 1)
        stamp = _micro_time(self._stamp_us)
        self._stamps[stamp] = not_before
        while len(self._stamps) > STAMPS_KEPT:
            self._stamps.popitem(last=False)
        return stamp
