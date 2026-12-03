"""Export of a run directory from the state volume: the request, the Job and its script."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import kubernetes_gate
from ..pipeline import run_record
from ..spec.fleet_resource import identity as fleet_resource
from . import objects as kubernetes_objects
from .objects import Owner

EXPORT_REQUEST = fleet_resource.EXPORT_REQUEST
EXPORT = "export"
MOUNT = "/narwhal-state"
EXPORT_LOG_BYTES = 8 * 1024 * 1024
EXPORT_RESERVE = 64 * 1024
EXPORT_SECONDS = 300
EXPORT_TTL_SECONDS = 600
MAX_ATTEMPTS = 64
REQUEST_MAX_BYTES = 64 * 1024
KEPT_ANSWERS = 4
EXPORT_INTERVAL_SECONDS = 5.0
RUNNING = "an export is running; retry"
SUMMARY = "narwhal-export "
_ATTEMPTS_ENV = "NARWHAL_EXPORT_ATTEMPTS"
_AFTER_ENV = "NARWHAL_EXPORT_AFTER"
_BYTES_ENV = "NARWHAL_EXPORT_BYTES"
_CAPPED_ENV = "NARWHAL_EXPORT_CAPPED"
NONCE = re.compile(r"[0-9a-f]{32}")
INSTANCE_DIRECTORY = re.compile(
    r"stages/[a-z0-9]([-a-z0-9]*[a-z0-9])?(/[A-Za-z0-9][A-Za-z0-9._-]*)?"
)
SAFE_PATH = re.compile(r"(?:[A-Za-z0-9_.+-]+/)*[A-Za-z0-9_.+-]+")
TEMPORARY = r"\..+(-[0-9a-f]{32}|\.[0-9]+|\.[0-9]+\.export)"
FINISHED = (
    run_record.PASSED,
    run_record.FAILED,
    run_record.CANCELLED,
    run_record.TIMEOUT,
    run_record.INVALIDATED,
)

SCRIPT = f"""import base64, gzip, hashlib, json, os, re, sys
root = sys.argv[1]
attempts = json.loads(os.environ[{_ATTEMPTS_ENV!r}])
after = os.environ.get({_AFTER_ENV!r}, "")
capped = os.environ.get({_CAPPED_ENV!r}) == "1"
budget = int(os.environ[{_BYTES_ENV!r}]) - {EXPORT_RESERVE}
safe = re.compile({SAFE_PATH.pattern!r})
temporary = re.compile({TEMPORARY!r})
owner = {{}}
for attempt in attempts:
    for top, dirs, names in os.walk(os.path.join(root, attempt)):
        dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(top, d)))
        for name in names:
            path = os.path.join(top, name)
            if temporary.fullmatch(name) or os.path.islink(path) or not os.path.isfile(path):
                continue
            owner[os.path.relpath(path, root).replace(os.sep, "/")] = attempt
# `after` names the last file sent of one attempt; the files of that attempt up to it were sent.
resumed = next((a for a in attempts if after.startswith(a + "/")), None)
manifest, used, large, unnamed, last = {{}}, 0, [], 0, ""
def read(rel):
    try:
        with open(os.path.join(root, rel), "rb") as source:
            return source.read()
    except OSError:
        return None
def pack(data):
    return gzip.compress(data, compresslevel=6, mtime=0)
def cost(rel, packed):
    return 2 * len(rel) + 4 * ((len(packed) + 2) // 3) + 160
def send(rel, data, packed):
    print({kubernetes_gate.FILE_GZ!r} + rel + " " + base64.b64encode(packed).decode(), flush=True)
    manifest[rel] = {{"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}}
record = read({run_record.RECORD!r})
if record is not None:
    packed = pack(record)
    if cost({run_record.RECORD!r}, packed) > budget:
        large.append({run_record.RECORD!r})
    else:
        used = cost({run_record.RECORD!r}, packed)
        send({run_record.RECORD!r}, record, packed)
# Every log carries the run record first, so a file that does not fit beside it fits in no log.
room = budget - used
paths = sorted(owner)
unsent = set()
for index, rel in enumerate(paths):
    if owner[rel] == resumed and rel <= after:
        continue
    if not safe.fullmatch(rel) or ".." in rel.split("/"):
        unnamed += 1
        continue
    data = read(rel)
    if data is None:
        continue
    packed = pack(data)
    if cost(rel, packed) > room:
        large.append(rel)
        continue
    if used + cost(rel, packed) > budget:
        unsent = {{owner[r] for r in paths[index:]}}
        break
    used += cost(rel, packed)
    send(rel, data, packed)
    last = rel
deferred = bool(unsent)
complete = [a for a in attempts if a not in unsent]
summary = {{"more": deferred or capped, "deferred": deferred, "large": large[:64],
            "unnamed": unnamed, "complete": complete, "last": last if deferred else ""}}
print({SUMMARY!r} + json.dumps(summary), flush=True)
print({kubernetes_gate.MANIFEST!r} + json.dumps(manifest, sort_keys=True), flush=True)
"""


@dataclass(frozen=True)
class Request:
    """Export request with a nonce, the attempts held by the workstation and a resume point."""

    nonce: str
    held: Mapping[str, Sequence[int]] = field(default_factory=dict)
    after: str = ""

    def value(self) -> str:
        """JSON text of the request."""
        held = {name: sorted(set(numbers)) for name, numbers in sorted(self.held.items())}
        text = json.dumps(
            {"nonce": self.nonce, "held": held, "after": self.after},
            sort_keys=True,
            separators=(",", ":"),
        )
        if len(text.encode()) > REQUEST_MAX_BYTES:
            raise ValueError(
                f"the export request holds more than {REQUEST_MAX_BYTES} bytes of attempts; "
                "start a new run directory"
            )
        return text

    @classmethod
    def parse(cls, text: str) -> Request:
        """Request parsed from its JSON text."""
        if not isinstance(text, str) or len(text.encode()) > REQUEST_MAX_BYTES:
            raise ValueError(f"{EXPORT_REQUEST} must be JSON of at most {REQUEST_MAX_BYTES} bytes")
        try:
            found = json.loads(text)
        except ValueError:
            raise ValueError(f"{EXPORT_REQUEST} is not JSON") from None
        if not isinstance(found, dict) or set(found) - {"nonce", "held", "after"}:
            raise ValueError(f"{EXPORT_REQUEST} holds only nonce, held and after")
        nonce = found.get("nonce")
        if not isinstance(nonce, str) or not NONCE.fullmatch(nonce):
            raise ValueError(f"{EXPORT_REQUEST}: nonce must be 32 lowercase hex digits")
        held = found.get("held", {})
        if not isinstance(held, dict) or not all(
            isinstance(name, str)
            and INSTANCE_DIRECTORY.fullmatch(name)
            and isinstance(numbers, list)
            and all(type(n) is int and 0 < n <= 1_000_000 for n in numbers)
            for name, numbers in held.items()
        ):
            raise ValueError(
                f"{EXPORT_REQUEST}: held maps stages/<stage>[/<instance>] to attempt numbers"
            )
        after = found.get("after", "")
        if not isinstance(after, str) or (after and not safe_path(after)):
            raise ValueError(f"{EXPORT_REQUEST}: after must be a run-relative file name")
        return cls(nonce, {name: tuple(numbers) for name, numbers in held.items()}, after)


def safe_path(name: str) -> bool:
    """Whether a name is a relative file path with safe characters and no parent part."""
    parts = name.split("/")
    return (
        len(name) <= 1024
        and bool(SAFE_PATH.fullmatch(name))
        and all(part not in ("", ".", "..") for part in parts)
    )


def finished_attempts(record: Mapping[str, Any]) -> list[tuple[str, int]]:
    """Finished attempts of a run record as pairs of stage directory and attempt number."""
    found = []
    for entry in record.get("stages", {}).values():
        directory = str(entry["directory"])
        parent, _, last = directory.rpartition("/attempt-")
        if not INSTANCE_DIRECTORY.fullmatch(parent) or not last.isdigit():
            continue
        latest = int(last)
        ended = entry["status"] in FINISHED
        found += [(parent, n) for n in range(1, latest + (1 if ended else 0))]
    return sorted(found)


def wanted(record: Mapping[str, Any], request: Request, directory: Path) -> list[str]:
    """Finished attempt directories not yet held by the workstation."""
    attempts = []
    for parent, number in finished_attempts(record):
        if number in request.held.get(parent, ()):
            continue
        relative = f"{parent}/attempt-{number}"
        path = directory / relative
        parts = [
            directory / Path(*relative.split("/")[:n]) for n in range(1, relative.count("/") + 2)
        ]
        if any(part.is_symlink() for part in parts) or not path.is_dir():
            continue
        attempts.append(relative)
    return sorted(attempts)


def finished(job: Mapping[str, Any]) -> bool:
    """Whether a Job completed or failed."""
    conditions = (job.get("status") or {}).get("conditions") or []
    return any(
        c.get("type") in ("Complete", "Failed") and c.get("status") == "True" for c in conditions
    )


def in_flight(answer: Mapping[str, Any]) -> bool:
    """Whether an answer names a Job that has not finished."""
    return bool(answer.get("job")) and "sha256" not in answer and not answer.get("error")


def kept(answers: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Answers that fit the kept count, and the answers dropped."""
    found = [dict(answer) for answer in answers]
    dropped = []
    while len(found) > KEPT_ANSWERS:
        index = next((n for n, answer in enumerate(found) if not in_flight(answer)), 0)
        dropped.append(found.pop(index))
    return found, dropped


def job_name(uid: str, nonce: str) -> str:
    """Name of the export Job for a fleet UID and a request nonce."""
    return f"{EXPORT}-{hashlib.sha256(f'{uid}:{nonce}'.encode()).hexdigest()[:12]}"


def job(
    owner: Owner,
    request: Request,
    attempts: Sequence[str],
    *,
    image: str,
    user: int,
    group: int,
    claim: str,
    runs: str,
) -> dict[str, Any]:
    """Export Job that prints the run record and the wanted attempts to its log."""
    name = job_name(owner.uid, request.nonce)
    capped = len(attempts) > MAX_ATTEMPTS
    attempts = list(attempts)[:MAX_ATTEMPTS]
    mounts = [
        {
            "name": "state",
            "mountPath": f"{MOUNT}/{run_record.RECORD}",
            "subPath": f"{runs}/{run_record.RECORD}",
            "readOnly": True,
        }
    ]
    mounts += [
        {
            "name": "state",
            "mountPath": f"{MOUNT}/{attempt}",
            "subPath": f"{runs}/{attempt}",
            "readOnly": True,
        }
        for attempt in attempts
    ]
    container = {
        "name": EXPORT,
        "image": image,
        "command": ["python3", "-I", "-B", "-c", SCRIPT, MOUNT],
        "env": [
            {"name": _ATTEMPTS_ENV, "value": json.dumps(list(attempts))},
            {"name": _AFTER_ENV, "value": request.after},
            {"name": _CAPPED_ENV, "value": "1" if capped else "0"},
            {"name": _BYTES_ENV, "value": str(EXPORT_LOG_BYTES)},
        ],
        "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}},
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "volumeMounts": mounts,
    }
    extra = {"gate": EXPORT}
    metadata = kubernetes_objects.metadata(owner, name, kubernetes_objects.GATE, extra=extra)
    metadata["ownerReferences"] = [{**owner.reference(), "controller": False}]
    document = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": metadata,
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": EXPORT_SECONDS,
            "ttlSecondsAfterFinished": EXPORT_TTL_SECONDS,
            "template": {
                "metadata": {"labels": kubernetes_objects.labels(kubernetes_objects.GATE, **extra)},
                "spec": {
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,
                    "enableServiceLinks": False,
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": user,
                        "runAsGroup": group,
                        "seccompProfile": {"type": kubernetes_objects.RUNTIME_DEFAULT},
                    },
                    "containers": [container],
                    "volumes": [
                        {
                            "name": "state",
                            "persistentVolumeClaim": {"claimName": claim, "readOnly": True},
                        }
                    ],
                },
            },
        },
    }
    kubernetes_objects.check_metadata(document)
    return document
