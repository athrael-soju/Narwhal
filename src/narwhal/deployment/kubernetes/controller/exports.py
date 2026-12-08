"""Controller side of evidence exports: the requests, their Jobs and their answers."""

from __future__ import annotations

import contextlib
import hashlib
import json
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from narwhal.runtime import kubernetes_api
from narwhal.runtime.kubernetes_api import (
    POD,
    Conflict,
    KubernetesError,
    LogTooLarge,
    NotFound,
)

from ...pipeline import run_record
from ...pipeline.runner.contract import check_directory
from ...spec.fleet_resource import identity as fleet_resource
from .. import export as kubernetes_export
from .. import jobs as kubernetes_jobs
from .. import objects as kubernetes_objects
from ..export import EXPORT_REQUEST
from ..objects import Owner
from ..target import deployment as kubernetes_target
from ..target import gate_runs
from . import controller as controller_module
from . import fleets, log, passes, runs

if TYPE_CHECKING:
    from .controller import Controller


class Exports:
    """Export requests of the fleets and the Jobs that serve them."""

    def __init__(self, controller: Controller) -> None:
        self.controller = controller
        self._export_pending: dict[str, dict[str, Any]] = {}
        self._export_seen: dict[str, str] = {}
        self._export_wake = threading.Event()
        self._export_last: dict[str, float] = {}

    def forget(self, uid: str) -> None:
        """Drop the time of the last export of a fleet."""
        self._export_last.pop(uid, None)

    def take_export(self, object_key: str, fleet: Mapping[str, Any], *, deleted: bool) -> None:
        """Queue the export request of a fleet event when its annotation is new."""
        with self.controller.lock:
            if deleted:
                self._export_pending.pop(object_key, None)
                self._export_seen.pop(object_key, None)
                return
            annotations = (fleet.get("metadata") or {}).get("annotations") or {}
            value = annotations.get(EXPORT_REQUEST)
            if not isinstance(value, str) or self._export_seen.get(object_key) == value:
                return
            self._export_seen[object_key] = value
            self._export_pending[object_key] = dict(fleet)
        self._export_wake.set()

    def export_once(self) -> int:
        """Serve the pending requests, follow the running Jobs and return the number of requests."""
        if not self.controller.lease.valid():
            return 0
        with self.controller.lock:
            pending, self._export_pending = self._export_pending, {}
            self._export_wake.clear()
        for object_key, fleet in pending.items():
            uid = fleets.uid(fleet)
            last = self._export_last.get(uid)
            if (
                last is not None
                and self.controller.monotonic() - last < kubernetes_export.EXPORT_INTERVAL_SECONDS
            ):
                with self.controller.lock:
                    self._export_pending.setdefault(object_key, fleet)
                continue
            try:
                if self._export(fleet):
                    self._export_last[uid] = self.controller.monotonic()
            except Exception as exc:
                log.log.exception("export request of %s failed", object_key)
                self._export_last[uid] = self.controller.monotonic()
                self._export_failed(fleet, exc)
        for fleet in self.controller.informer.items():
            try:
                self._follow_exports(fleet)
            except Exception:
                log.log.exception("export Jobs of %s not followed", kubernetes_api.key(fleet))
        return len(pending)

    def _follow_exports(self, fleet: Mapping[str, Any]) -> None:
        for entry in list(self.controller.export_records.get(fleets.uid(fleet)) or []):
            if not entry.get("job") or "sha256" in entry or entry.get("error"):
                continue
            ended = self._export_ended(str(entry["job"]), str(entry["uid"]))
            if ended is not None:
                answer = {k: entry[k] for k in ("nonce", "job", "uid")}
                self.controller.answer(fleet, {**answer, **ended})

    def _export_ended(self, name: str, uid: str) -> dict[str, Any] | None:
        """Answer fields of an export Job that ended, or None while it runs."""
        pods = [
            pod
            for pod in self.controller.client.list(
                POD, labels={gate_runs.JOB_NAME_LABEL: name}
            ).items
            if any(
                reference.get("kind") == "Job"
                and reference.get("uid") == uid
                and reference.get("controller") is True
                for reference in (pod.get("metadata") or {}).get("ownerReferences") or []
            )
        ]
        if len(pods) > 1:
            names = ", ".join(sorted(pod["metadata"]["name"] for pod in pods))
            return {"error": f"more than one pod claims export Job {name}: {names}"[:1024]}
        for pod in pods:
            pod_name = pod["metadata"]["name"]
            phase = (pod.get("status") or {}).get("phase")
            if phase == "Succeeded":
                try:
                    data = self.controller.client.log(
                        pod_name,
                        container=kubernetes_export.EXPORT,
                        limit_bytes=kubernetes_export.EXPORT_LOG_BYTES,
                    )
                except LogTooLarge:
                    limit = kubernetes_export.EXPORT_LOG_BYTES
                    return {"error": f"export Job {name} logged more than {limit} bytes"}
                digest = hashlib.sha256(data).hexdigest()
                return {"pod": pod_name, "sha256": digest, "size": len(data)}
            if phase == "Failed":
                return {"error": f"export Job {name}'s pod {pod_name} failed"}
            if cause := kubernetes_jobs.never_runs(pod, scheduled=False):
                return {"error": f"export Job {name}: {cause}"[:1024]}
        job = self.controller.client.get(kubernetes_target.JOB, name)
        if job is None or job["metadata"].get("uid") != uid:
            return {"error": f"export Job {name} is gone"}
        conditions = (job.get("status") or {}).get("conditions") or []
        if any(c.get("type") == "Failed" and c.get("status") == "True" for c in conditions):
            return {"error": f"export Job {name} failed"}
        return None

    def _export_failed(self, fleet: Mapping[str, Any], error: Exception) -> None:
        """Send the error of a failed export to the client."""
        detail = passes.message(f"the export failed: {str(error) or type(error).__name__}")
        try:
            request = kubernetes_export.Request.parse(
                str(fleet["metadata"]["annotations"][EXPORT_REQUEST])
            )
            self.controller.answer(fleet, {"nonce": request.nonce, "error": detail[:1024]})
        except Exception:
            log.log.exception("export request of %s not answered", kubernetes_api.key(fleet))

    def _export(self, fleet: Mapping[str, Any]) -> bool:
        """Start or refuse the export Job of a request and return whether it wrote an answer."""
        uid = fleets.uid(fleet)
        value = ((fleet.get("metadata") or {}).get("annotations") or {}).get(EXPORT_REQUEST)
        try:
            request = kubernetes_export.Request.parse(str(value))
        except ValueError as exc:
            log.log.warning("export request refused: %s", exc)
            nonce = None
            with contextlib.suppress(ValueError, TypeError, AttributeError):
                nonce = json.loads(str(value)).get("nonce")
            if isinstance(nonce, str) and kubernetes_export.NONCE.fullmatch(nonce):
                self.controller.answer(
                    fleet, {"nonce": nonce, "error": passes.message(str(exc))[:1024]}
                )
                return True
            return False
        status = fleet.get("status") if isinstance(fleet.get("status"), dict) else {}
        answered = self.controller.export_records.get(uid, (status or {}).get("exports") or [])
        if any(entry.get("nonce") == request.nonce for entry in answered):
            return False
        if self._export_running(fleet, answered):
            self.controller.answer(
                fleet, {"nonce": request.nonce, "error": kubernetes_export.RUNNING}
            )
            return True
        directory = runs.run_directory(self.controller.state, self.controller.namespace, uid)
        try:
            if not (directory / run_record.RECORD).is_file():
                raise ValueError("the controller has written no run record for the fleet yet")
            check_directory(directory)
            record = run_record.read(directory)
            attempts = kubernetes_export.wanted(record, request, directory)
            output = kubernetes_export.render(directory, request, attempts)
            document = kubernetes_export.job(
                Owner.of(fleet),
                request,
                kubernetes_export.part_count(len(output)),
                image=self.controller.settings.image,
                user=self.controller.settings.user,
                group=self.controller.settings.group,
            )
        except subprocess.SubprocessError as exc:
            error = getattr(exc, "stderr", None) or b""
            detail = error.decode(errors="replace").strip().splitlines()[-1:] or [
                type(exc).__name__
            ]
            self.controller.answer(
                fleet,
                {
                    "nonce": request.nonce,
                    "error": f"the export was not rendered: {detail[0]}"[:1024],
                },
            )
            return True
        except (ValueError, OSError) as exc:
            self.controller.answer(
                fleet,
                {"nonce": request.nonce, "error": passes.message(str(exc))[:1024]},
            )
            return True
        name = document["metadata"]["name"]
        try:
            created = self.controller.writer.create(kubernetes_target.JOB, document)
        except Conflict:
            found = self.controller.client.get(kubernetes_target.JOB, name)
            if found is None:
                raise
            uid = (found.get("metadata") or {}).get("uid") or "unknown"
            message = (
                f"export Job {name} (uid {uid}) already exists and the controller did not "
                "create it, so nothing of it is read or imported; delete it, then export again"
            )
            log.log.warning("export request %s refused: %s", request.nonce, message)
            self.controller.answer(fleet, {"nonce": request.nonce, "error": message[:1024]})
            return True
        except KubernetesError as exc:
            message = f"export Job {name} was not created: {exc}"
            log.log.warning("export request %s refused: %s", request.nonce, message)
            self.controller.answer(
                fleet, {"nonce": request.nonce, "error": passes.message(message)[:1024]}
            )
            return True
        try:
            for part in kubernetes_export.parts(Owner.of(fleet), created, output):
                self.controller.writer.create(kubernetes_target.CONFIG_MAP, part)
        except KubernetesError as exc:
            message = f"the parts of export Job {name} were not created: {exc}"
            log.log.warning("export request %s refused: %s", request.nonce, message)
            self.delete_export_job(created["metadata"])
            self.controller.answer(
                fleet, {"nonce": request.nonce, "error": passes.message(message)[:1024]}
            )
            return True
        log.log.info(
            "export Job %s for request %s: %d attempts", name, request.nonce, len(attempts)
        )
        self.controller.answer(
            fleet, {"nonce": request.nonce, "job": name, "uid": created["metadata"]["uid"]}
        )
        return True

    def _export_running(
        self, fleet: Mapping[str, Any], answers: Sequence[Mapping[str, Any]]
    ) -> bool:
        """Whether an export Job of the fleet still runs, once the unanswered Jobs are deleted."""
        uid = fleets.uid(fleet)
        by_uid = {str(entry["uid"]): entry for entry in answers if entry.get("uid")}
        running = False
        listed = self.controller.client.list(
            kubernetes_target.JOB, labels={fleet_resource.GATE_LABEL: kubernetes_export.EXPORT}
        )
        for job in listed.items:
            metadata = job.get("metadata") or {}
            if not any(
                reference.get("uid") == uid for reference in metadata.get("ownerReferences") or []
            ):
                continue
            entry = by_uid.get(str(metadata.get("uid")))
            if metadata.get("deletionTimestamp"):
                continue
            if kubernetes_export.finished(job):
                if entry is None:
                    self.delete_export_job(metadata)
            elif entry is None or entry.get("error"):
                self.delete_export_job(metadata)
            elif kubernetes_export.in_flight(entry):
                running = True
        return running

    def delete_export_job(self, metadata: Mapping[str, Any]) -> None:
        """Delete an export Job by name and UID."""
        name, uid = str(metadata.get("name") or ""), str(metadata.get("uid") or "")
        if not name or not uid:
            return
        try:
            self.controller.writer.delete(
                kubernetes_target.JOB, name, propagation=kubernetes_objects.BACKGROUND, uid=uid
            )
        except (NotFound, Conflict):
            return
        except KubernetesError as exc:
            log.log.warning("export Job %s not deleted: %s", name, exc)
            return
        log.log.info("deleted export Job %s", name)

    def export_work(self, stop: threading.Event) -> None:
        """Serve export requests until stopped."""
        while not stop.is_set():
            self._export_wake.wait(controller_module.WORK_WAIT_SECONDS)
            try:
                self.export_once()
            except Exception:
                log.log.exception("controller export worker failed")
                time.sleep(controller_module.RETRY_SECONDS)
