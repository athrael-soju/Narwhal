"""Fleet requests: the `fleet-request` annotation, the routers' replies and the answers."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from narwhal.runtime.kubernetes_api import (
    KubernetesError,
    NotFound,
)

from ....fleet import record as fleet_record
from ...pipeline import run_record
from ...pipeline.runner.contract import Cancelled, Interrupted, check_directory
from ...remote import StepFailed
from ...spec.inputs import InputError
from .. import fleet as kubernetes_fleet
from .. import objects as kubernetes_objects
from ..fleet import FLEET_REQUEST
from ..target import deployment as kubernetes_target
from ..target.deployment import FLEET
from . import controller as controller_module
from . import fleets, log, passes, runs

if TYPE_CHECKING:
    from .controller import Controller


def _nonce_of(value: object) -> tuple[str, str]:
    """Return the nonce and verb of a fleet request that may be refused, or empty strings."""
    try:
        found = json.loads(str(value))
    except ValueError:
        return "", ""
    if not isinstance(found, dict):
        return "", ""
    nonce, verb = found.get("nonce"), found.get("verb")
    if not isinstance(nonce, str) or not kubernetes_fleet.NONCE.fullmatch(nonce):
        return "", ""
    return nonce, verb if isinstance(verb, str) else ""


class FleetRequests:
    """Fleet requests: the `fleet-request` annotation, the routers' replies and the answers."""

    def __init__(self, controller: Controller) -> None:
        self.controller = controller
        self._fleet_pending: dict[str, dict[str, Any]] = {}
        self._fleet_seen: dict[str, str] = {}
        self._fleet_wake = threading.Event()
        self._fleet_last: dict[str, float] = {}
        self._fleet_running: str | None = None

    def forget(self, uid: str) -> None:
        """Drop what this controller remembers of fleet `uid`'s requests."""
        self._fleet_last.pop(uid, None)

    def take_fleet_request(
        self, object_key: str, fleet: Mapping[str, Any], *, deleted: bool
    ) -> None:
        """Queue the fleet's `narwhal fleet` request when its value is new."""
        with self.controller.lock:
            if deleted:
                self._fleet_pending.pop(object_key, None)
                self._fleet_seen.pop(object_key, None)
                return
            annotations = (fleet.get("metadata") or {}).get("annotations") or {}
            value = annotations.get(FLEET_REQUEST)
            if not isinstance(value, str) or self._fleet_seen.get(object_key) == value:
                return
            self._fleet_seen[object_key] = value
            running = self._fleet_running
        if running is not None and self.controller.lease.valid():
            nonce, verb = _nonce_of(value)
            if nonce and nonce != running:
                self._fleet_answer(
                    fleet, kubernetes_fleet.refused(nonce, verb, kubernetes_fleet.RUNNING)
                )
                return
        with self.controller.lock:
            self._fleet_pending[object_key] = dict(fleet)
        self._fleet_wake.set()

    def fleet_once(self) -> int:
        """Run every queued fleet request, one at a time, and return how many were taken."""
        if not self.controller.lease.valid():
            return 0
        with self.controller.lock:
            pending, self._fleet_pending = self._fleet_pending, {}
            self._fleet_wake.clear()
        for object_key, fleet in pending.items():
            uid = fleets.uid(fleet)
            last = self._fleet_last.get(uid)
            if (
                last is not None
                and self.controller.monotonic() - last < kubernetes_fleet.REQUEST_INTERVAL_SECONDS
            ):
                with self.controller.lock:
                    self._fleet_pending.setdefault(object_key, fleet)
                continue
            try:
                if self._fleet_request(fleet):
                    self._fleet_last[uid] = self.controller.monotonic()
            except Exception:
                log.log.exception("fleet request of %s failed", object_key)
        return len(pending)

    def _fleet_request(self, fleet: Mapping[str, Any]) -> bool:
        """Run the fleet's request in a router-check Job and answer it."""
        uid = fleets.uid(fleet)
        value = ((fleet.get("metadata") or {}).get("annotations") or {}).get(FLEET_REQUEST)
        try:
            request = kubernetes_fleet.Request.parse(value)
        except ValueError as exc:
            log.log.warning("fleet request refused: %s", exc)
            nonce, verb = _nonce_of(value)
            if nonce:
                self._fleet_answer(
                    fleet,
                    kubernetes_fleet.refused(nonce, verb, passes.message(str(exc))),
                )
                return True
            return False
        status = fleet.get("status") if isinstance(fleet.get("status"), dict) else {}
        answered = self.controller.fleet_answers.get(uid, (status or {}).get("fleetRequests") or [])
        found = [entry for entry in answered if entry.get("nonce") == request.nonce]
        if found and kubernetes_fleet.in_flight(found[0]):
            # No request runs now, so the controller before this one took it and never answered.
            message = "the controller restarted while the request ran"
            if request.verb != "status":
                message += (
                    f"; whether the router ran the {request.verb} is unknown, so check with "
                    "narwhal fleet status before you repeat it"
                )
            self._fleet_answer(
                fleet,
                kubernetes_fleet.refused(request.nonce, request.verb, passes.message(message)),
            )
            return True
        if found:
            return False
        directory = runs.run_directory(self.controller.state, self.controller.namespace, uid)
        with self.controller.lock:
            self._fleet_running = request.nonce
        try:
            try:
                if not (directory / run_record.RECORD).is_file():
                    raise ValueError("the controller has written no run record for the fleet yet")
                check_directory(directory)
                deployment = self.controller.reconciler.deployment(
                    directory, self.controller.env(fleet)
                )
                self._fleet_answer(fleet, {"nonce": request.nonce, "verb": request.verb})
                started = datetime.now(UTC).isoformat()
                document = deployment.routers.fleet_request(
                    request.nonce, request.verb, request.engines, request.deadline_s
                )
            except (
                InputError,
                KubernetesError,
                StepFailed,
                OSError,
                ValueError,
                LookupError,
            ) as exc:
                message = "; ".join(exc.problems) if isinstance(exc, InputError) else str(exc)
                self._fleet_answer(
                    fleet,
                    kubernetes_fleet.refused(request.nonce, request.verb, passes.message(message)),
                )
                return True
            except (Interrupted, Cancelled) as exc:
                # The Job ended unread (an API outage or a lost pod): the router may have acted.
                message = f"the router-check Job was interrupted ({exc})"
                if request.verb != "status":
                    message += (
                        f"; whether the router ran the {request.verb} is unknown, so check with "
                        "narwhal fleet status before you repeat it"
                    )
                self._fleet_answer(
                    fleet,
                    kubernetes_fleet.refused(request.nonce, request.verb, passes.message(message)),
                )
                return True
            job = kubernetes_objects.job_name("router-check", uid, "fleet", request.nonce, 0, 0)
            document = {
                **document,
                "target": kubernetes_target.TARGET,
                "namespace": self.controller.namespace,
                "nonce": request.nonce,
                "at": started,
                "finished_at": datetime.now(UTC).isoformat(),
            }
            if request.verb in kubernetes_fleet.ACTIONS:
                try:
                    fleet_record.append(directory, document)
                except (OSError, ValueError) as exc:
                    log.log.warning("fleet request %s not logged: %s", request.nonce, exc)
            log.log.info(
                "fleet request %s: %s %s", request.nonce, request.verb, document.get("outcome")
            )
            self._fleet_answer(fleet, kubernetes_fleet.answer(request, document, job))
            return True
        finally:
            with self.controller.lock:
                self._fleet_running = None

    def _fleet_answer(self, fleet: Mapping[str, Any], answer: dict[str, Any]) -> None:
        """Name a fleet request's answer in `status.fleetRequests`, keeping the latest ones."""
        uid = fleets.uid(fleet)
        with self.controller.status_lock:
            status = fleet.get("status") if isinstance(fleet.get("status"), dict) else {}
            others = [
                dict(entry)
                for entry in self.controller.fleet_answers.get(
                    uid, (status or {}).get("fleetRequests") or []
                )
                if entry.get("nonce") != answer["nonce"]
            ]
            self.controller.fleet_answers[uid] = kubernetes_fleet.kept([*others, answer])
            operations: list[dict[str, Any]] = [
                {"op": "test", "path": "/metadata/uid", "value": uid}
            ]
            if self.controller.written.get(uid) or status:
                operations.append(
                    {
                        "op": "add",
                        "path": "/status/fleetRequests",
                        "value": self.controller.fleet_answers[uid],
                    }
                )
            else:
                operations.append(
                    {
                        "op": "add",
                        "path": "/status",
                        "value": {"fleetRequests": self.controller.fleet_answers[uid]},
                    }
                )
            try:
                written = self.controller.writer.patch(
                    FLEET, fleet["metadata"]["name"], operations, status=True
                )
            except NotFound:
                return
            except (KubernetesError, ValueError) as exc:
                log.log.warning("fleet request answer not written: %s", exc)
                self.controller.written[uid] = None
                return
            self.controller.written[uid] = dict(written.get("status") or {})

    def fleet_work(self, stop: threading.Event) -> None:
        """Run fleet request passes until `stop` is set, retrying after a failed pass."""
        while not stop.is_set():
            self._fleet_wake.wait(controller_module.WORK_WAIT_SECONDS)
            try:
                self.fleet_once()
            except Exception:
                log.log.exception("controller fleet request worker failed")
                time.sleep(controller_module.RETRY_SECONDS)
