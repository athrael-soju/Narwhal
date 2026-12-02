"""The controller's settings file, checked against the namespace's state volume."""

from __future__ import annotations

import dataclasses
import json
import math
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...spec import release_manifest
from ...spec.fleet_env import STATE_EXPORTS, VolumePolicy, state_exports
from .. import inputs as k8s_inputs
from .. import objects as kubernetes_objects
from .log import log

MOUNTINFO = Path("/proc/self/mountinfo")


KEY_CHECK_SECONDS = 900.0


_SECRET_KEY = re.compile(r"[-._a-zA-Z0-9]{1,253}")


SECRET_POLICY_SUFFIX = "-secrets"


@dataclass(frozen=True)
class Settings:
    """controller.json, as the narwhal chart writes it."""

    values: Mapping[str, Any]
    policy: VolumePolicy
    runtime_classes: tuple[str, ...]
    admission_policy: str
    key_check_period: float = KEY_CHECK_SECONDS
    image: str = ""
    user: int = 0
    group: int = 0
    fleet: str = ""
    # {"secretName", "userKey", "passwordKey", "owner"}: the Secret to create, and the
    # Deployment that owns it.
    grafana_admin: Mapping[str, str] | None = None

    @classmethod
    def of(cls, values: Mapping[str, Any]) -> Settings:
        """Return the settings `values` describe, or raise ValueError listing each problem."""
        problems = [
            f"{name} must name a Kubernetes object"
            for name in ("stateClaim", "engineServiceAccount", "admissionPolicy")
            if not isinstance(values.get(name), str)
            or not k8s_inputs.DNS_NAME.fullmatch(values[name])
        ]
        runtime_classes = values.get("runtimeClassNames") or []
        if not isinstance(runtime_classes, list) or not all(
            isinstance(name, str) for name in runtime_classes
        ):
            problems.append("runtimeClassNames must list RuntimeClass names")
        for name in (
            "modelVolumeSources",
            "modelHostPathPrefixes",
            "modelNfsServers",
            "modelNfsPathPrefixes",
            "modelCsiDrivers",
        ):
            found = values.get(name, [])
            if not isinstance(found, list) or not all(isinstance(item, str) for item in found):
                problems.append(f"{name} must list strings")
        period = values.get("keyCheckPeriodSeconds", KEY_CHECK_SECONDS)
        if (
            isinstance(period, bool)
            or not isinstance(period, int | float)
            or not math.isfinite(period)
            or period <= 0
        ):
            problems.append("keyCheckPeriodSeconds must be a positive number of seconds")
        image = values.get("image", "")
        if not (isinstance(image, str) and kubernetes_objects.DIGEST.fullmatch(image)):
            problems.append("image must name the controller's image by registry digest")
        for name, what in (
            ("hostImage", "narwhal-host"),
            ("haproxyImage", "HAProxy"),
            ("prometheusImage", "Prometheus"),
            ("grafanaImage", "Grafana"),
        ):
            found = values.get(name, "")
            if not isinstance(found, str) or (
                found and not kubernetes_objects.DIGEST.fullmatch(found)
            ):
                problems.append(f"{name} must name the {what} image by registry digest")
        engine_images = values.get("engineImages", {})
        if not isinstance(engine_images, dict) or not all(
            isinstance(backend, str)
            and isinstance(found, str)
            and kubernetes_objects.DIGEST.fullmatch(found)
            for backend, found in engine_images.items()
        ):
            problems.append("engineImages must map each backend to its image by registry digest")
        manifest = values.get("releaseManifest", "")
        if not isinstance(manifest, str):
            problems.append("releaseManifest must hold a release manifest's JSON")
        elif manifest:
            # Only a fleet that pins a release reads the manifest; failing would stop every fleet.
            try:
                release_manifest.parse(manifest.encode())
            except release_manifest.ManifestError as error:
                log.warning(
                    "releaseManifest: %s; a fleet that sets spec.release is refused until the "
                    "chart carries that release's manifest",
                    error,
                )
        ids = [values.get(name, 0) for name in ("runAsUser", "runAsGroup")]
        if not all(type(n) is int and 0 <= n < 2**31 for n in ids):
            problems.append("runAsUser and runAsGroup must be user and group IDs")
        fleet = values.get("fleet", "")
        if not isinstance(fleet, str):
            problems.append("fleet must be a string")
        grafana_admin = values.get("grafanaAdmin")
        if grafana_admin is not None and not _grafana_admin(grafana_admin):
            problems.append(
                "grafanaAdmin must give secretName and owner as object names, and userKey and "
                "passwordKey as two Secret keys"
            )
        if problems:
            raise ValueError("controller settings: " + "; ".join(problems))
        return cls(
            dict(values),
            VolumePolicy.from_values(values),
            tuple(runtime_classes),
            str(values["admissionPolicy"]),
            float(period),
            str(image),
            int(ids[0]),
            int(ids[1]),
            str(fleet),
            dict(grafana_admin) if grafana_admin is not None else None,
        )

    @property
    def secret_policy(self) -> str:
        """Return the admission policy that lets the controller create only its own Secrets."""
        return self.admission_policy + SECRET_POLICY_SUFFIX

    @classmethod
    def load(cls, path: Path) -> Settings:
        """Return the settings in the JSON file `path`."""
        try:
            values = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"cannot read the controller settings {path}: {exc}") from None
        if not isinstance(values, dict):
            raise ValueError(f"{path} must hold one JSON object")
        return cls.of(values)

    def backed_by(self, exports: Sequence[tuple[str, str]]) -> Settings:
        """Return these settings with the NFS exports behind the state volume.

        No model volume may reach those exports.
        """
        values = {**self.values, STATE_EXPORTS: [list(export) for export in exports]}
        return dataclasses.replace(self, values=values, policy=VolumePolicy.from_values(values))


def _grafana_admin(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != {
        "secretName",
        "userKey",
        "passwordKey",
        "owner",
    }:
        return False
    names, keys = (value["secretName"], value["owner"]), (value["userKey"], value["passwordKey"])
    return (
        all(isinstance(n, str) and k8s_inputs.DNS_NAME.fullmatch(n) for n in names)
        and all(isinstance(k, str) and _SECRET_KEY.fullmatch(k) for k in keys)
        and keys[0] != keys[1]
    )


def read_state_exports(state: Path, mountinfo: Path = MOUNTINFO) -> tuple[tuple[str, str], ...]:
    """Return the NFS exports behind the state claim, read from this process's mount of it."""
    try:
        text = mountinfo.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        log.warning(
            "cannot read %s, so no model volume is checked against the state volume's storage: %s",
            mountinfo,
            exc,
        )
        return ()
    exports = state_exports(text, os.path.realpath(state))
    if exports:
        log.info(
            "the state volume is the NFS export %s; no model volume may reach it",
            ", ".join(f"{server}:{path}" for server, path in exports),
        )
    else:
        log.info("the state volume is no NFS mount; keep model volumes off its storage")
    return exports
