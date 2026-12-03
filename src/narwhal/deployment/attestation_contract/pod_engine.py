"""Identity and records of an engine that runs in a Kubernetes pod."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from narwhal.files import write_private

from ...engines.pod_identity import PodIdentity, read_identity, service_account_namespace
from ..launch_engine import pod as pod_steps
from ..launch_engine.checkpoint import checkpoint_status
from ..launch_engine.plan import POD_ADDRESS

POD_ROOT = Path("/")
POD_NAME_ENV = "NARWHAL_POD_NAME"
IDENTITY_RECORD = "pod-identity.json"
CONTAINERS = "containers"
BINDING_FIELDS = (
    "pod_uid",
    "container_id",
    "image_id",
    "started_at",
    "pid",
    "start_ticks",
)


def pod_path(path: Path) -> Path:
    """Location of an absolute pod path under the pod root."""
    return POD_ROOT / path.relative_to("/")


@dataclass(frozen=True)
class PodEngine:
    """Live engine container of a pod with its allocated transfer device."""

    identity: PodIdentity
    transfer_device: dict

    @property
    def directory(self) -> Path:
        """Record directory of the engine process."""
        return pod_path(pod_steps.ENGINE) / f"{self.identity.pid}-{self.identity.start_ticks}"

    def binding(self) -> dict:
        """Image and container IDs that bind a capture to the engine."""
        return {"image_id": self.identity.image_id, "container_id": self.identity.container_id}

    def environment(self, values: dict[str, str]) -> dict[str, str]:
        """Engine environment with the pod address and the allocated HCA filled in."""
        return {
            **{
                name: value.replace(POD_ADDRESS, self.identity.pod_ip)
                for name, value in values.items()
            },
            "UCX_NET_DEVICES": self.transfer_device["ucx_net_devices"],
        }


def live_pod(checked: dict) -> PodEngine:
    """Engine of the pod that runs this attestation container."""
    name = os.environ.get(POD_NAME_ENV, "")
    if not name:
        raise ValueError(
            f"{POD_NAME_ENV} is unset; a Kubernetes engine's attestation binds in its pod, so "
            "run this in the pod's attestation container"
        )
    device = checked.get("transfer_device")
    if not isinstance(device, dict) or not isinstance(device.get("ucx_net_devices"), str):
        raise ValueError(
            "the check of the pod records no allocated HCA; check the pod's records again"
        )
    identity = read_identity(
        service_account_namespace(), name, checked["pod_uid"], checked["planned_image"]
    )
    return PodEngine(identity, device)


def engine_home(pod_evidence: Path, container_id: str) -> Path:
    """Directory of one engine container in the pod evidence."""
    return pod_evidence / CONTAINERS / container_id


def write_identity(engine: PodEngine, attempt: Path) -> Path:
    """Write the pod identity record of an engine into the attempt."""
    destination = attempt / IDENTITY_RECORD
    record = {**engine.identity.record(), "transfer_device": engine.transfer_device}
    write_private(destination, json.dumps(record, indent=2) + "\n")
    return destination


def require_identity(engine: PodEngine, attempt: Path) -> Path:
    """Check that the engine still has the identity recorded in the attempt."""
    path = attempt / IDENTITY_RECORD
    recorded = json.loads(path.read_text())
    live = engine.identity.record()
    for name in BINDING_FIELDS:
        if recorded.get(name) != live[name]:
            raise ValueError(
                f"the engine's {name} is {live[name]}, not the {recorded.get(name)} the "
                f"attempt's {IDENTITY_RECORD} records; the engine container started again"
            )
    return path


def engine_record(engine: PodEngine, name: str) -> Path:
    """Path of a record written by the serve step of the engine container."""
    path = engine.directory / name
    if not path.is_file():
        raise ValueError(
            f"{path} is missing; the engine container's serve step writes it for process "
            f"{engine.identity.pid}"
        )
    return path


def recorded_inspection(engine: PodEngine, name: str, argv: list[str], log: Path) -> str:
    """Standard output of an inspection recorded by the engine container, saved to a log."""
    records = json.loads(engine_record(engine, pod_steps.INSPECTIONS_RECORD).read_text())
    record = records.get(name)
    if not isinstance(record, dict):
        raise ValueError(f"the engine container recorded no {name} inspection")
    if record.get("argv") != argv:
        raise ValueError(f"the engine container's {name} inspection ran other arguments")
    write_private(log, f"{record.get('stdout', '')}\nSTDERR\n{record.get('stderr', '')}")
    if "error" in record:
        raise ValueError(f"the {name} inspection failed: {record['error']}; inspect {log}")
    if record.get("returncode") != 0:
        raise ValueError(f"the {name} inspection exited {record.get('returncode')}; inspect {log}")
    return str(record["stdout"])


def require_model_files(checked: dict) -> None:
    """Check that the pod's model files match the status hashed by the checkpoint init container."""
    recorded = checked.get("model_status_sha256")
    if not isinstance(recorded, str):
        raise ValueError(
            "the check of the pod records no model file status; check the pod's records again"
        )
    model = pod_path(pod_steps.MODEL)
    try:
        status = checkpoint_status(model, contained=True)
    except (OSError, ValueError) as error:
        raise ValueError(f"the model files under {model} are unreadable: {error}") from error
    if status != recorded:
        raise ValueError(
            f"the model files under {model} changed after the pod's checkpoint init container "
            "hashed them; replace the pod, whose new init containers hash them again"
        )


def model_config() -> Path:
    """Path of the model configuration file in the pod."""
    return pod_path(pod_steps.MODEL) / "config.json"
