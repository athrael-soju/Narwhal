"""The fleet controller, which runs the Kubernetes stage graph for the namespace's `NarwhalFleet`.

Only the holder of the controller Lease acts, and every write goes through a transport that refuses
it while the Lease is not valid.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from narwhal.runtime import kubernetes_api, kubernetes_lease
from narwhal.runtime.kubernetes_api import (
    ApiClient,
    Informer,
    Kind,
    KubernetesError,
    NotFound,
    WatchEvent,
    WorkQueue,
)

from ...spec.fleet_resource.identity import STAGES
from .. import export as kubernetes_export
from .. import inputs as k8s_inputs
from .. import rollout as kubernetes_rollout
from ..cluster import Cluster
from ..graph import KUBERNETES_GRAPH
from ..placement import EngineNodes
from ..target import deployment as kubernetes_target
from ..target.deployment import FLEET
from . import exports, fleet_requests, fleets, grafana, passes, publish, reconcile
from .fencing import FencedCluster, Leadership
from .log import log
from .settings import Settings

STATE = Path(kubernetes_target.STATE)
# Follows client-go's leader election: a 15 s lease, a 10 s renew deadline, a renewal every 2 s.
LEASE_SECONDS = 15
RENEW_DEADLINE_SECONDS = 10
RETRY_SECONDS = 2.0
FENCE_SECONDS = 0.5
# Progress is a stage wait or an API answer; the longest gap is an API request with retries.
PROGRESS_SECONDS = 600.0
RESYNC_SECONDS = 60.0
# Each write waits at most this long per phase (connect, pool, send, reply), so one sent while the
# Lease is valid lands within 4.8 s, inside the 5 s between renew deadline and lease duration.
WRITE_TIMEOUT_SECONDS = 1.2
WORK_WAIT_SECONDS = 1.0
HEARTBEAT_SECONDS = 600.0

SECRET = Kind("", "v1", "Secret", "secrets")


SECRET = Kind("", "v1", "Secret", "secrets")

ENGINES_STOPPED = "EnginesStopped"


class Controller:
    """The reconciler of the namespace's NarwhalFleet while it holds the controller Lease."""

    def __init__(
        self,
        client: ApiClient,
        *,
        writer: ApiClient | None = None,
        settings: Settings,
        lease: Leadership,
        state: Path = STATE,
        cluster: Callable[[Mapping[str, str], Path], Cluster] | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        exit: Callable[[int], Any] = os._exit,
    ) -> None:
        self.client = client
        self.writer = writer or client
        self.namespace = client.namespace
        self.settings = settings
        self.lease = lease
        self.state = state
        self.clock = clock
        self.monotonic = monotonic
        self._exit = exit
        self.queue = WorkQueue(clock=monotonic)
        self.informer = Informer(
            client,
            FLEET,
            namespace=self.namespace,
            handler=self._handle,
            resync_s=RESYNC_SECONDS,
            clock=monotonic,
        )
        self.lock = threading.Lock()
        self.current_pass: passes.Pass | None = None
        self._seen: dict[str, tuple[str, int, str]] = {}
        self.written: dict[str, dict[str, Any] | None] = {}
        self.ready: dict[str, int] = {}
        self.previous: dict[str, list[str]] = {}
        self.nodes: dict[str, EngineNodes] = {}
        self.held: dict[str, dict[str, str]] = {}
        self._said: dict[str, passes.Said] = {}
        self.notes = passes.PassNotes(0.0)
        self.export_records: dict[str, list[dict[str, Any]]] = {}
        self.fleet_answers: dict[str, list[dict[str, Any]]] = {}
        # One status write at a time. The informer's handler takes this lock under its own, so no
        # holder of this one takes the informer's.
        self.status_lock = threading.RLock()
        self.progress_at: float | None = None
        self.stuck_said = False
        self.reconciler = reconcile.Reconciler(
            self, cluster or (lambda env, logs: FencedCluster(client, self.writer))
        )
        self.publisher = publish.Publisher(self)
        self.exports = exports.Exports(self)
        self.fleet_requests = fleet_requests.FleetRequests(self)
        self.grafana = grafana.GrafanaAdmin(self)

    def elect(self) -> bool:
        """Claim or renew the Lease once and return whether this controller may act now."""
        try:
            if self.lease.owned and self.stuck():
                return self.lease.valid()
            if not (self.lease.owned and self.lease.renew()):
                self.lease.claim()
        except kubernetes_lease.LeaseError as exc:
            log.warning("controller Lease: %s", exc)
        return self.lease.valid()

    def renew(self) -> None:
        """Renew the Lease once, unless the running pass shows no progress."""
        if self.stuck():
            return
        try:
            self.lease.renew()
        except kubernetes_lease.LeaseError as exc:
            log.warning("controller Lease renewal: %s", exc)

    def progress(self) -> None:
        """Note that the running pass made progress: a wait of a stage, or an API answer."""
        if self.progress_at is not None:
            self.progress_at = self.monotonic()

    def stuck(self) -> bool:
        """Return whether a pass runs and has shown no progress for `PROGRESS_SECONDS`."""
        since = self.progress_at
        if since is None or self.monotonic() - since <= PROGRESS_SECONDS:
            return False
        if not self.stuck_said:
            self.stuck_said = True
            log.error(
                "the pass has shown no progress for %.0fs; the controller stops renewing its "
                "Lease and ends once the Lease lapses, and the next holder adopts its Jobs",
                self.monotonic() - since,
            )
        return True

    def fence(self) -> None:
        """End the process once the Lease is no longer valid."""
        if not self.lease.valid():
            log.error("the controller Lease is lost; stopping without touching any Job")
            self._exit(1)

    def pump(self) -> None:
        """Follow one watch of the namespace's fleets, listing again after a 410."""
        self.informer.pump()

    def _handle(self, event: WatchEvent) -> None:
        fleet = event.object
        object_key = kubernetes_api.key(fleet)
        uid, generation, requested = (
            fleets.uid(fleet),
            fleets.generation(fleet),
            fleets.requested_at(fleet),
        )
        with self.lock:
            running = (
                self.current_pass
                if self.current_pass is not None and self.current_pass.key == object_key
                else None
            )
        before = self._seen.get(object_key)
        self.exports.take_export(object_key, fleet, deleted=event.type == "DELETED")
        self.fleet_requests.take_fleet_request(object_key, fleet, deleted=event.type == "DELETED")
        # A fleet gone: deleted, or made again under the name with a new uid. Its pass ends.
        gone = {before[0] if before else "", running.uid if running else ""} - {"", uid}
        if event.type == "DELETED":
            gone.add(uid)
        for old in gone:
            self.written.pop(old, None)
            self.ready.pop(old, None)
            self.previous.pop(old, None)
            self.nodes.pop(old, None)
            self.reconciler.forget(old)
            self.export_records.pop(old, None)
            self.exports.forget(old)
            self.fleet_answers.pop(old, None)
            self.fleet_requests.forget(old)
        if running is not None and running.uid in gone:
            running.stop.cancel(*STAGES)
        if event.type == "DELETED":
            self._seen.pop(object_key, None)
            self.queue.add(object_key)
            return
        seen = (uid, generation, requested)
        if event.type == "MODIFIED" and before == seen:
            return
        if running is not None and running.uid == uid and generation != running.generation:
            self.interrupt(running, fleet)
        # Recorded last: a handler that raises hears the event again.
        self._seen[object_key] = seen
        self.queue.add(object_key)

    def interrupt(self, running: passes.Pass, fleet: Mapping[str, Any]) -> None:
        """Stop a pass an edit overtook.

        Otherwise the pass stops at the next instance.
        """
        if fleets.spec(fleet).get("stopped"):
            running.stop.cancel(*STAGES)
            return
        try:
            digests = self._digests(fleet)
        except (ValueError, KeyError) as exc:
            log.info("the edited fleet is refused (%s); stopping at the next instance", exc)
            running.stop.request()
            return
        changed = {
            fact
            for fact in digests.keys() | running.digests.keys()
            if digests.get(fact) != running.digests.get(fact)
        }
        stages = {rerun.stage for fact in changed for rerun in KUBERNETES_GRAPH.reruns(fact)}
        log.info(
            "fleet edited during a pass: %s changed; cancelling %s",
            ", ".join(sorted(changed)) or "no input",
            ", ".join(sorted(stages)) or "nothing, stopping at the next instance",
        )
        if stages:
            running.stop.cancel(*sorted(stages))
        else:
            running.stop.request()

    def env(self, fleet: Mapping[str, Any]) -> dict[str, str]:
        """Return the deployment environment of `fleet` under the controller settings."""
        return kubernetes_rollout.settings_env(fleet, self.settings.values)

    def _digests(self, fleet: Mapping[str, Any]) -> dict[str, str]:
        found = k8s_inputs.inputs(self.env(fleet), policy=self.settings.policy)
        return {name: value.digest for name, value in found.items()}

    def work_once(self, timeout_s: float = 0.0) -> bool:
        """Reconcile the next queued fleet and return whether one was reconciled."""
        if not self.lease.valid():
            return False
        object_key = self.queue.get(timeout_s)
        if object_key is None:
            return False
        try:
            if not self.lease.valid():
                self.queue.add(object_key)
                return False
            self.reconciler.reconcile(object_key)
        finally:
            self.queue.done(object_key)
        return True

    def answer(self, fleet: Mapping[str, Any], answer: dict[str, Any]) -> None:
        """Name the export request's answer in `status.exports`, keeping the latest ones.

        The Job of each answer it drops is deleted.
        """
        uid = fleets.uid(fleet)
        with self.status_lock:
            status = fleet.get("status") if isinstance(fleet.get("status"), dict) else {}
            others = [
                dict(entry)
                for entry in self.export_records.get(uid, (status or {}).get("exports") or [])
                if entry.get("nonce") != answer["nonce"]
            ]
            self.export_records[uid], dropped = kubernetes_export.kept([*others, answer])
            for entry in dropped:
                if entry.get("job") and entry.get("uid"):
                    self.exports.delete_export_job({"name": entry["job"], "uid": entry["uid"]})
            operations: list[dict[str, Any]] = [
                {"op": "test", "path": "/metadata/uid", "value": uid}
            ]
            if self.written.get(uid) or status:
                operations.append(
                    {"op": "add", "path": "/status/exports", "value": self.export_records[uid]}
                )
            else:
                operations.append(
                    {"op": "add", "path": "/status", "value": {"exports": self.export_records[uid]}}
                )
            try:
                written = self.writer.patch(
                    FLEET, fleet["metadata"]["name"], operations, status=True
                )
            except NotFound:
                return
            except (KubernetesError, ValueError) as exc:
                log.warning("export answer not written: %s", exc)
                self.written[uid] = None
                return
            self.written[uid] = dict(written.get("status") or {})

    def _lines(self, outcome: passes.Outcome) -> tuple[str, ...]:
        return (passes.outcome_line(outcome)[1], *self.notes.notes)

    def changed(self, uid: str, outcome: passes.Outcome) -> bool:
        """Return whether this reconcile has something to say the last logged pass did not."""
        said = self._said.get(uid)
        return said is None or said.lines != self._lines(outcome)

    def log_pass(self, fleet: Mapping[str, Any], outcome: passes.Outcome) -> None:
        """Log the reconcile's outcome and the routes it held, when it has news."""
        uid, now = fleets.uid(fleet), self.monotonic()
        lines = self._lines(outcome)
        said = self._said.get(uid)
        if self.notes.ran or said is None or said.lines != lines:
            level, text = passes.outcome_line(outcome)
            since = datetime.fromtimestamp(self.notes.started, UTC).strftime("%H:%M:%S")
            log.log(
                level, "pass of generation %d from %s: %s", fleets.generation(fleet), since, text
            )
            for note in self.notes.notes:
                log.info("%s", note)
            self._said[uid] = passes.Said(lines, now)
            return
        said.quiet += 1
        if now - said.at >= HEARTBEAT_SECONDS:
            log.info(
                "%d passes of generation %d since the last line, each: %s",
                said.quiet,
                fleets.generation(fleet),
                "; ".join(lines),
            )
            said.at, said.quiet = now, 0

    def serve(self) -> None:
        """Run until the Lease is lost."""
        while not self.elect():
            time.sleep(RETRY_SECONDS)
        log.info("holding the controller Lease")
        for thread in self.threads(threading.Event()):
            thread.start()
        while True:
            time.sleep(FENCE_SECONDS)
            self.fence()

    def threads(self, stop: threading.Event) -> list[threading.Thread]:
        """Return the controller's daemon threads, unstarted, each ending once `stop` is set."""
        return [
            threading.Thread(target=target, args=(stop,), name=name, daemon=True)
            for name, target in (
                ("informer", self.informer.run),
                ("lease", self._renew),
                ("worker", self._work),
                ("grafana-admin", self.grafana.grafana_admin_work),
                ("exports", self.exports.export_work),
                ("fleet-requests", self.fleet_requests.fleet_work),
            )
        ]

    def _renew(self, stop: threading.Event) -> None:
        while not stop.wait(RETRY_SECONDS):
            self.renew()

    def _work(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.work_once(WORK_WAIT_SECONDS)
            except Exception:
                log.exception("controller worker failed")
                time.sleep(RETRY_SECONDS)
