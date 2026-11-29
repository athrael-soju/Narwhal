"""The evidence a Kubernetes engine pod keeps in its own directory, as its attestation sidecar
serves it to the gate Jobs.

The pod's directory is an emptyDir, so no gate Job can mount it. The sidecar serves what the
gates read there on `EVIDENCE_PATH`: the records the checkpoint and runtime-check steps
wrote, and for each engine container its published attempt, or the record of why it published
none. It serves nothing it keeps private, such as an attempt that holds the engine's key. With
an engine key, only a caller that sends the key reads it, as only a caller with the key reads
the engine.

`fetch` runs in a gate Job. It asks the sidecar until the evidence the gate waits for is there,
and writes it beneath a directory laid out as the pod's own, so the checks that read a pod's
directory read it unchanged.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from ...engines.attestation import EVIDENCE_PATH
from ..launch_engine import pod as pod_steps
from .capture import PUBLISHED, REFUSED, published_attempt
from .pod_engine import CONTAINERS

SCHEMA = "narwhal.pod-evidence"
SCHEMA_VERSION = 1
RECORDS = (pod_steps.CHECKPOINT_RECORD, pod_steps.RUNTIME_RECORD)
# A served file's path within the pod's directory: plain parts only.
_RELATIVE = re.compile(r"(?:[A-Za-z0-9_.+-]+/)*[A-Za-z0-9_.+-]+")
# How often a gate asks the sidecar again.
FETCH_POLL_S = 2.0


def _regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def collect(pod_evidence: Path) -> dict[str, bytes]:
    """What the gates read in the pod's directory, by path within it."""
    found: dict[str, bytes] = {}
    for name in RECORDS:
        if _regular(pod_evidence / name):
            found[name] = (pod_evidence / name).read_bytes()
    containers = pod_evidence / CONTAINERS
    if not containers.is_dir():
        return found
    for home in sorted(containers.iterdir()):
        if not home.is_dir() or home.is_symlink():
            continue
        base = f"{CONTAINERS}/{home.name}"
        if _regular(home / REFUSED):
            found[f"{base}/{REFUSED}"] = (home / REFUSED).read_bytes()
        if not _regular(home / PUBLISHED):
            continue
        attempt = published_attempt(home)
        found[f"{base}/{PUBLISHED}"] = (home / PUBLISHED).read_bytes()
        for path in sorted(attempt.rglob("*")):
            if _regular(path):
                found[f"{base}/{path.relative_to(home).as_posix()}"] = path.read_bytes()
    return found


def document(pod_evidence: Path) -> dict[str, Any]:
    """The sidecar's answer on EVIDENCE_PATH."""
    return {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "files": {
            name: base64.b64encode(data).decode() for name, data in collect(pod_evidence).items()
        },
    }


def authorized(expected: Mapping[str, str] | None, sent: str | None) -> bool:
    """Whether a request may read the evidence: any request for an engine without a key, and
    otherwise one whose Authorization header is the engine's."""
    key = next((v for k, v in (expected or {}).items() if k.lower() == "authorization"), "")
    if not key:
        return True
    return sent is not None and hmac.compare_digest(sent, key)


def files(answer: Any) -> dict[str, bytes]:
    """The files of a sidecar's answer, refused when it is malformed or names an unsafe path."""
    if (
        not isinstance(answer, dict)
        or answer.get("schema") != SCHEMA
        or answer.get("schema_version") != SCHEMA_VERSION
        or not isinstance(answer.get("files"), dict)
    ):
        raise ValueError("the sidecar's evidence is no narwhal.pod-evidence document")
    found = {}
    for name, value in answer["files"].items():
        if (
            not isinstance(name, str)
            or not _RELATIVE.fullmatch(name)
            or ".." in PurePosixPath(name).parts
            or not isinstance(value, str)
        ):
            raise ValueError(f"the sidecar's evidence names the unsafe file {name!r}")
        try:
            found[name] = base64.b64decode(value, validate=True)
        except binascii.Error:
            raise ValueError(f"the sidecar's evidence holds {name} in an unreadable form") from None
    return found


def evidence_url(attestation_url: str) -> str:
    """The sidecar's EVIDENCE_PATH beside the attestation route the plan pins."""
    url = urlsplit(attestation_url)
    return urlunsplit((url.scheme, url.netloc, EVIDENCE_PATH, "", ""))


def _replace(directory: Path, found: Mapping[str, bytes]) -> None:
    staged = Path(tempfile.mkdtemp(prefix=".evidence-", dir=directory.parent))
    for name, data in found.items():
        target = staged.joinpath(*PurePosixPath(name).parts)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
    shutil.rmtree(directory, ignore_errors=True)
    staged.rename(directory)


def records_ready(directory: Path) -> str | None:
    """None while the pod's records are missing, "" once both are there."""
    return "" if all(_regular(directory / name) for name in RECORDS) else None


def published_ready(container_id: str) -> Callable[[Path], str | None]:
    """A wait for engine container `container_id`'s published attempt: None while it has none,
    "" once it has, and the sidecar's reason once it refused to publish one."""

    def ready(directory: Path) -> str | None:
        home = directory / CONTAINERS / container_id
        if _regular(home / PUBLISHED):
            return ""
        if _regular(home / REFUSED):
            return json.loads((home / REFUSED).read_text())["error"]
        return None

    return ready


def fetch(
    url: str,
    into: Path,
    ready: Callable[[Path], str | None],
    *,
    headers: Mapping[str, str] | None,
    seconds: float,
    client: httpx.Client | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Ask the sidecar at `url` until `ready` passes on what it serves, written to `into`.

    Raise ValueError with the sidecar's reason once `ready` names one, or with the last answer
    once `seconds` pass.
    """
    deadline = clock() + seconds
    into.parent.mkdir(parents=True, exist_ok=True)
    last = "no answer yet"
    owned = client is None
    client = client or httpx.Client(timeout=30)
    try:
        while True:
            try:
                response = client.get(url, headers=dict(headers or {}))
                if response.status_code == 200:
                    _replace(into, files(response.json()))
                    reason = ready(into)
                    if reason:
                        raise ValueError(reason)
                    if reason == "":
                        return
                    last = "the sidecar serves it without the evidence this gate waits for"
                else:
                    last = f"HTTP {response.status_code}: {response.text[:200]}"
            except (httpx.HTTPError, json.JSONDecodeError) as error:
                last = f"{type(error).__name__}: {error}"
            if clock() > deadline:
                raise ValueError(
                    f"the attestation sidecar at {url} served no such evidence in {seconds:g}s; "
                    f"its last answer: {last}"
                )
            sleep(FETCH_POLL_S)
    finally:
        if owned:
            client.close()
