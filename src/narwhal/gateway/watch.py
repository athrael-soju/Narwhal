"""Watches that feed the Lease and the router pods to the picker."""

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
MIN_WATCH_S = 1.0
MIN_SILENCE_S = 1.0
RELEASED_SILENCE_S = 30.0


class WatchClient(Protocol):
    """Kubernetes API operations used by a watch."""

    def get(
        self, kind: k.Kind, name: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Object by name, or None when it does not exist."""
        ...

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
    ) -> Iterator[k.WatchEvent]:
        """Watch events of a kind since a resource version."""
        ...


def _version(obj: Mapping[str, Any]) -> str:
    return str((obj.get("metadata") or {}).get("resourceVersion") or "")


class NamedWatch:
    """Watch of one named object that delivers each change to a callback."""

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
        """Read the object and follow its changes until the stop event is set."""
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
    """Seconds a Lease watch may stay silent before it is read again, or None for no bound."""
    spec = lease.get("spec") or {}
    duration = spec.get("leaseDurationSeconds")
    if not isinstance(duration, int | float) or isinstance(duration, bool) or duration <= 0:
        return None
    if not spec.get("holderIdentity"):
        return RELEASED_SILENCE_S
    return max(MIN_SILENCE_S, picker.stale_after(float(duration)))


def watches(clients: Callable[[], WatchClient], picker: Picker, lease: str) -> list[NamedWatch]:
    """Watches of the Lease and of each router pod, each with its own client."""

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
