"""Keep the picker's view of the router Lease and the router pods current.

Each `NamedWatch` follows one object by name: it reads the object, then watches it with a
`metadata.name` field selector from the version it read, which RBAC rules restricted to that
name authorize. So the picker's Role needs only `get` and `watch` on the one Lease and the two
router pods, and the picker reads nothing else in the namespace. A deleted or absent object is
read again every `poll_s`; a watch that expired (410) reads the object again.

A half-open connection to the API server raises nothing: the watch just goes quiet. The holder
renews the Lease more often than the picker's `stale_after` its duration, so the Lease watch
that hears nothing for that long reads the Lease again on a new connection. It finds the silence by
the time the picker would stop picking the holder, and a request held then gets its router
once the next renewal arrives.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any, Protocol

from ..runtime import kubernetes_api as k
from .picker import Picker

log = logging.getLogger("narwhal.gateway.watch")

POLL_S = 0.5
# A watch that ends sooner than this waits out the rest before the next one.
MIN_WATCH_S = 1.0
# The shortest silence a Lease watch waits out before it reads the Lease again.
MIN_SILENCE_S = 1.0
# The silence a watch of a released Lease waits out. Nobody renews it, so a quiet watch is
# expected; the bound only limits how long a lost connection could hide the next claim.
RELEASED_SILENCE_S = 30.0


class WatchClient(Protocol):
    """The verbs a `NamedWatch` needs: `kubernetes_api.ApiClient` in a pod."""

    def get(
        self, kind: k.Kind, name: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None: ...

    def watch(
        self,
        kind: k.Kind,
        *,
        resource_version: str,
        namespace: str | None = None,
        labels: Mapping[str, str] | None = None,
        fields: Mapping[str, str] | None = None,
        timeout_s: float = k.WATCH_TIMEOUT_S,
        read_timeout_s: float | None = None,
    ) -> Iterator[k.WatchEvent]: ...


def _version(obj: Mapping[str, Any]) -> str:
    return str((obj.get("metadata") or {}).get("resourceVersion") or "")


class NamedWatch:
    """Deliver one named object to `deliver(obj, written)` each time it changes.

    `written` is False for an object read with get and True for one a watch saw change, and
    `obj` is None while the object does not exist. `silence(obj)` is how long a watch may hear
    nothing after it last saw `obj` before the object is read again, or None to wait for the
    server to end the watch.
    """

    def __init__(
        self,
        client: WatchClient,
        kind: k.Kind,
        name: str,
        deliver: Callable[[dict[str, Any] | None, bool], None],
        *,
        poll_s: float = POLL_S,
        timeout_s: float = k.WATCH_TIMEOUT_S,
        backoff: k.Backoff | None = None,
        clock: Callable[[], float] = time.monotonic,
        silence: Callable[[Mapping[str, Any]], float | None] | None = None,
    ) -> None:
        self.kind = kind
        self.name = name
        self._client = client
        self._deliver = deliver
        self._poll_s = poll_s
        self._timeout_s = timeout_s
        self._backoff = backoff or k.Backoff(base_s=0.5, cap_s=10.0)
        self._clock = clock
        self._silence = silence

    def run(self, stop: threading.Event) -> None:
        """Read and watch until `stop` is set, backing off after each failure."""
        failures = 0
        while not stop.is_set():
            try:
                found = self._client.get(self.kind, self.name)
                self._deliver(found, False)
                failures = 0
                if found is None:
                    stop.wait(self._poll_s)
                    continue
                self._follow(found, stop)
            except k.Gone:
                log.info("%s %s watch expired; reading it again", self.kind.kind, self.name)
            except (k.KubernetesError, ValueError) as exc:
                log.warning("%s %s: %s", self.kind.kind, self.name, exc)
                stop.wait(self._backoff.delay(failures))
                failures += 1

    def _follow(self, found: dict[str, Any], stop: threading.Event) -> None:
        """Watch from the version of `found` until the object is deleted or `stop` is set."""
        version = _version(found)
        while not stop.is_set():
            started = self._clock()
            options: dict[str, Any] = {}
            if self._silence is not None and (silence := self._silence(found)) is not None:
                options["read_timeout_s"] = silence
            for event in self._client.watch(
                self.kind,
                resource_version=version,
                fields={"metadata.name": self.name},
                timeout_s=self._timeout_s,
                **options,
            ):
                version = _version(event.object) or version
                if event.type == "BOOKMARK":
                    continue
                if event.type == "DELETED":
                    self._deliver(None, True)
                    return
                found = event.object
                self._deliver(found, True)
                if stop.is_set():
                    return
            if self._clock() - started < MIN_WATCH_S:
                stop.wait(MIN_WATCH_S)


def lease_silence(lease: Mapping[str, Any], picker: Picker) -> float | None:
    """How long the Lease watch may hear nothing: until the picker stops picking an unrenewed
    holder. The holder renews more often than that, so a quiet watch is a lost connection, not a
    quiet Lease. A released Lease waits `RELEASED_SILENCE_S`, and a Lease with no duration, whose
    holder the picker never picks, waits for the server to end the watch: None."""
    spec = lease.get("spec") or {}
    duration = spec.get("leaseDurationSeconds")
    if not isinstance(duration, int | float) or isinstance(duration, bool) or duration <= 0:
        return None
    if not spec.get("holderIdentity"):
        return RELEASED_SILENCE_S
    return max(MIN_SILENCE_S, picker.stale_after(float(duration)))


def watches(clients: Callable[[], WatchClient], picker: Picker, lease: str) -> list[NamedWatch]:
    """One watch of the Lease and one of each router pod, each on its own client."""

    def lease_seen(obj: dict[str, Any] | None, written: bool) -> None:
        picker.observe_lease(obj, written=written)

    def pod_seen(pod: str) -> Callable[[dict[str, Any] | None, bool], None]:
        return lambda obj, written: picker.observe_pod(pod, obj)

    return [
        NamedWatch(
            clients(),
            k.LEASE,
            lease,
            lease_seen,
            silence=lambda obj: lease_silence(obj, picker),
        ),
        *(NamedWatch(clients(), k.POD, pod, pod_seen(pod)) for pod in picker.pods),
    ]
