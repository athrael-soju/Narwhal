"""The Grafana admin Secret the controller makes for the monitoring stack."""

from __future__ import annotations

import math
import secrets
import threading
from typing import TYPE_CHECKING

from narwhal.runtime.kubernetes_api import (
    DEPLOYMENT,
    Conflict,
    KubernetesError,
)

from .. import objects as kubernetes_objects
from . import controller as controller_module
from . import log

if TYPE_CHECKING:
    from .controller import Controller


GRAFANA_ADMIN_USER = "admin"


GRAFANA_PASSWORD_BYTES = 24


GRAFANA_ADMIN_SECONDS = 60.0


_EXISTS = "exists"


_GRAFANA_LABELS = (
    "app.kubernetes.io/name",
    "app.kubernetes.io/instance",
    "app.kubernetes.io/component",
)


class GrafanaAdmin:
    """The Grafana admin Secret the controller makes for the monitoring stack."""

    def __init__(self, controller: Controller) -> None:
        self.controller = controller
        self._grafana_admin_due = -math.inf
        self._grafana_admin_said = ""

    def grafana_admin_once(self) -> None:
        """Create the Grafana admin Secret when its check is due, each minute once it exists."""
        if (
            not self.controller.lease.valid()
            or self.controller.monotonic() < self._grafana_admin_due
        ):
            return
        made = self.make_grafana_admin()
        self._grafana_admin_due = self.controller.monotonic() + (
            GRAFANA_ADMIN_SECONDS if made else 0.0
        )

    def make_grafana_admin(self) -> bool:
        """Create the Grafana admin Secret the settings name, owned by its Deployment.

        The controller cannot read the Secret, so the create's answer says whether it exists.
        """
        admin = self.controller.settings.grafana_admin
        if admin is None:
            return True
        try:
            owner = self.controller.client.get(DEPLOYMENT, admin["owner"])
            if owner is None:
                return self._grafana_admin_waits(f"no Deployment {admin['owner']} owns it yet")
            self.controller.writer.create(
                controller_module.SECRET,
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {
                        "name": admin["secretName"],
                        "namespace": self.controller.namespace,
                        "labels": {
                            **{
                                name: value
                                for name, value in (
                                    (owner.get("metadata") or {}).get("labels") or {}
                                ).items()
                                if name in _GRAFANA_LABELS
                            },
                            kubernetes_objects.MANAGED_BY_LABEL: kubernetes_objects.MANAGER,
                        },
                        "ownerReferences": [
                            {
                                "apiVersion": DEPLOYMENT.api_version,
                                "kind": DEPLOYMENT.kind,
                                "name": admin["owner"],
                                "uid": owner["metadata"]["uid"],
                            }
                        ],
                    },
                    "type": "Opaque",
                    "immutable": True,
                    "stringData": {
                        admin["userKey"]: GRAFANA_ADMIN_USER,
                        admin["passwordKey"]: secrets.token_urlsafe(GRAFANA_PASSWORD_BYTES),
                    },
                },
            )
        except Conflict:
            if self._grafana_admin_said != _EXISTS:
                log.log.info(
                    "the Grafana admin Secret %s exists; leaving it as it is", admin["secretName"]
                )
                self._grafana_admin_said = _EXISTS
            return True
        except KubernetesError as exc:
            return self._grafana_admin_waits(str(exc))
        log.log.info("created the Grafana admin Secret %s", admin["secretName"])
        self._grafana_admin_said = _EXISTS
        return True

    def _grafana_admin_waits(self, reason: str) -> bool:
        if reason != self._grafana_admin_said:
            log.log.warning("cannot create the Grafana admin Secret yet: %s", reason)
            self._grafana_admin_said = reason
        return False

    def grafana_admin_work(self, stop: threading.Event) -> None:
        # Its own thread, so a pass that waits on its Jobs does not hold the Secret back.
        """Run Grafana admin passes until `stop` is set."""
        while not stop.is_set():
            try:
                self.grafana_admin_once()
            except Exception:
                log.log.exception("controller Grafana admin worker failed")
            stop.wait(controller_module.WORK_WAIT_SECONDS)
