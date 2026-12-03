"""Capture attempts of an engine's attestation evidence and their publication."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import time
import uuid
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx

from narwhal.files import digest, write_private

from ...redaction import redact_secrets
from ..launch_engine import pod as pod_steps
from ..launch_engine.backend import (
    CacheRegistration,
    LiveModelDimensions,
    engine_backend,
    plan_launcher,
)
from ..launch_engine.docker import container_output
from ..launch_engine.plan import credentials
from .document import STARTUP_LOG, generate
from .evidence import (
    capture_model_dimensions,
    checked_plan,
    container_start,
    live_identity,
    read_json,
    write_private_json,
)
from .pod_engine import (
    IDENTITY_RECORD,
    PodEngine,
    engine_home,
    engine_record,
    live_pod,
    write_identity,
)

ATTEMPTS = "attestation"
PUBLISHED = "published-attestation.json"
FAILURE = "capture-failure.json"
REFUSED = "capture-refused.json"
ATTEMPT_NAME = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}")


@dataclass(frozen=True)
class CaptureContext:
    """Launch directory, attempt directory and plan passed to the captures of an engine backend."""

    run: Path
    attempt: Path
    plan: dict


@dataclass(frozen=True)
class Capture:
    """One named capture step with its output file."""

    name: str
    output: str
    action: Callable[[], object]


class CaptureFailed(ValueError):
    """Failure of one capture step of an attempt."""

    def __init__(self, capture: Capture, cause: Exception) -> None:
        reason = f"missing field {cause}" if isinstance(cause, KeyError) else str(cause)
        super().__init__(f"Capture {capture.name} ({capture.output}) failed: {reason}")
        self.capture = capture.name
        self.reason = reason


class AlreadyPublished(ValueError):
    """Refusal to capture an engine that has a published attestation."""

    def __init__(self, attempt: str) -> None:
        super().__init__(
            f"Attempt {attempt} already published this engine's attestation; capture again "
            "only for a fresh launch"
        )
        self.attempt = attempt


CAPTURE_ERRORS = (OSError, ValueError, KeyError, subprocess.SubprocessError, httpx.HTTPError)


def save_startup_log(run: Path, attempt: Path) -> Path:
    """Save the startup log of the live engine in the attempt, with its credentials redacted."""
    plan, checked, _ = checked_plan(run)
    identity = live_identity(run, plan, checked)
    if isinstance(identity, PodEngine):
        data = engine_record(identity, pod_steps.STARTUP_LOG).read_bytes()
    elif isinstance(identity, str):
        since = container_start(run)["started_at"]
        output = container_output(run, plan, identity, "--since", since)
        data = output.encode("utf-8", errors="surrogateescape")
    else:
        data = (run / "startup.log").read_bytes()
    text = data.decode("utf-8", errors="surrogateescape")
    data = redact_secrets(text, credentials(run, plan)).encode("utf-8", errors="surrogateescape")
    destination = attempt / STARTUP_LOG
    write_private(destination, data)
    return destination


def live_cache_layout(run: Path, plan: dict, checked: dict) -> Path:
    """Path of the cache layout record of the live engine."""
    if plan.get("backend") == "kubernetes":
        return engine_record(live_pod(checked), pod_steps.CACHE_LAYOUT)
    return run / "cache-layout.json"


def captures(run: Path, attempt: Path, representative_layout: str | None = None) -> list[Capture]:
    """Capture steps of an engine, ending with the attestation document."""
    plan, checked, _ = checked_plan(run)
    engine = plan_launcher(plan)
    registration = engine if isinstance(engine, CacheRegistration) else None
    if representative_layout is not None:
        if registration is None:
            label = engine_backend(plan.get("engine")).label
            raise ValueError(
                f"{label} engines register no cache layout to match a representative's"
            )
        layout = registration.cache_layout(live_cache_layout(run, plan, checked))
        if layout != representative_layout:
            raise ValueError(
                f"Resolved layout {layout} differs from the representative's "
                f"{representative_layout}"
            )
    dimensions = (
        "model-dimensions.live.json"
        if isinstance(engine, LiveModelDimensions)
        else "model-dimensions.json"
    )
    pod = plan.get("backend") == "kubernetes"
    steps = [
        *(
            [
                Capture(
                    "pod-identity",
                    IDENTITY_RECORD,
                    lambda: write_identity(live_pod(checked), attempt),
                )
            ]
            if pod
            else []
        ),
        Capture("startup-log", STARTUP_LOG, lambda: save_startup_log(run, attempt)),
        Capture("model-dimensions", dimensions, lambda: capture_model_dimensions(run, attempt)),
        *engine.attestation_captures(CaptureContext(run, attempt, plan)),
    ]
    steps.append(Capture("document", "engine-attestation.json", lambda: generate(run, attempt)))
    return steps


def attestation_home(run: Path, plan: dict, pod_evidence: Path | None) -> Path:
    """Directory that holds the attempts and the published attestation of an engine."""
    if not require_pod_evidence(plan, pod_evidence):
        return run
    assert pod_evidence is not None
    _, checked, _ = checked_plan(run)
    return engine_home(pod_evidence, live_pod(checked).identity.container_id)


def require_home(home: Path, attempt: Path) -> None:
    """Check that the attempt attests the engine container named by its directory."""
    bound = read_json(attempt / IDENTITY_RECORD).get("container_id")
    if bound != home.name:
        raise ValueError(
            f"the attempt attests engine container {bound}, not container {home.name} whose "
            "directory holds it; the engine container started again during the capture"
        )


def require_pod_evidence(plan: dict, pod_evidence: Path | None) -> bool:
    """Whether the plan's engine runs in a pod, checked against the pod evidence option."""
    pod = plan.get("backend") == "kubernetes"
    if pod_evidence is not None and not pod:
        raise ValueError(
            "--pod-evidence names the directory of a Kubernetes engine pod; this plan's engine "
            "runs on a host"
        )
    if pod_evidence is None and pod:
        raise ValueError(
            "a Kubernetes plan's attestation binds to its engine pod and lies in the pod's "
            "own directory; pass --pod-evidence naming that directory"
        )
    return pod


def published_attempt(home: Path) -> Path:
    """Capture attempt named by the published attestation record of an engine."""
    path = home / PUBLISHED
    if not path.is_file():
        raise ValueError(f"{PUBLISHED} is missing; capture the engine's attestation first")
    record = read_json(path)
    name = record.get("attempt")
    if not isinstance(name, str) or ATTEMPT_NAME.fullmatch(name) is None:
        raise ValueError(f"{PUBLISHED} names no capture attempt")
    attempt = home / ATTEMPTS / name
    document = attempt / "engine-attestation.json"
    if digest(document) != record["document_sha256"]:
        raise ValueError(f"{document} differs from the document {PUBLISHED} names")
    return attempt


def new_attempt(home: Path) -> Path:
    """Create a private attempt directory named by the time and a random suffix."""
    attempts = home / ATTEMPTS
    attempts.mkdir(mode=0o700, parents=True, exist_ok=True)
    attempt = attempts / f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:8]}"
    attempt.mkdir(mode=0o700)
    return attempt


def refuse_published(home: Path) -> None:
    """Raise AlreadyPublished when the engine has a published attestation."""
    if (home / PUBLISHED).exists():
        raise AlreadyPublished(str(read_json(home / PUBLISHED).get("attempt")))


def _share(path: Path, mode: int, *, directory: bool) -> None:
    """Give the group of the sidecar access to one file or directory written by a capture."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if directory else os.O_NONBLOCK)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise ValueError(
            f"{path} is not the {'directory' if directory else 'file'} the "
            f"capture wrote, or a link: {error}"
        ) from error
    try:
        info = os.fstat(descriptor)
        if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
            raise ValueError(
                f"{path} is not the {'directory' if directory else 'file'} the capture wrote"
            )
        os.fchown(descriptor, -1, os.getegid())
        os.fchmod(descriptor, mode)
    finally:
        os.close(descriptor)


def _tree(attempt: Path) -> Iterator[tuple[Path, bool]]:
    """Paths under a capture attempt, each with whether it is a directory."""
    yield attempt, True
    for root, directories, files in os.walk(attempt, followlinks=False):
        for name in sorted(directories + files):
            path = Path(root) / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"{path} is a symbolic link; a capture writes none")
            yield path, stat.S_ISDIR(info.st_mode)


def holding(attempt: Path, secrets: Collection[str]) -> list[str]:
    """Files of an attempt that contain one of the secrets."""
    needles = [secret.encode() for secret in secrets if secret]
    found = []
    for path, directory in _tree(attempt):
        if not directory and any(needle in path.read_bytes() for needle in needles):
            found.append(path.relative_to(attempt).as_posix())
    return found


def share(home: Path, attempt: Path, secrets: Collection[str] = ()) -> None:
    """Open an attempt to the group, and refuse an attempt that holds the engine's credential."""
    for folder in (home.parent, home, home / ATTEMPTS):
        _share(folder, 0o750, directory=True)
    leaked = holding(attempt, secrets)
    if leaked:
        message = (
            f"the capture attempt {attempt.name} holds the engine's credential in "
            f"{', '.join(leaked)}, so it stays private; nothing is published"
        )
        refusal = home / REFUSED
        refusal.unlink(missing_ok=True)
        write_private_json(refusal, {"attempt": attempt.name, "files": leaked, "error": message})
        _share(refusal, 0o640, directory=False)
        raise ValueError(message)
    for path, directory in _tree(attempt):
        _share(path, 0o750 if directory else 0o640, directory=directory)


def publish(home: Path, attempt: Path, *, shared: bool = False) -> Path:
    """Record an attempt as the only published attestation of its engine."""
    if attempt.parent != home / ATTEMPTS or ATTEMPT_NAME.fullmatch(attempt.name) is None:
        raise ValueError(f"{attempt} is not a capture attempt of {home}")
    destination = home / PUBLISHED
    record = {
        "attempt": attempt.name,
        "document_sha256": digest(attempt / "engine-attestation.json"),
    }
    temporary = destination.with_name(destination.name + f".tmp-{uuid.uuid4().hex}")
    try:
        write_private_json(temporary, record)
        if shared:
            _share(temporary, 0o640, directory=False)
        try:
            os.link(temporary, destination)
        except FileExistsError:
            refuse_published(home)
            raise
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def capture(
    run: Path, representative_layout: str | None = None, *, pod_evidence: Path | None = None
) -> Path:
    """Run every capture of a started engine in a new attempt and publish the attestation."""
    require_pod_evidence(read_json(run / "launch.json"), pod_evidence)
    plan, _, _ = checked_plan(run)
    home = attestation_home(run, plan, pod_evidence)
    if pod_evidence is not None:
        for path in (home.parent, home):
            if path.is_symlink():
                raise ValueError(f"{path} is a symbolic link; the sidecar writes none there")
    refuse_published(home)
    attempt = new_attempt(home)
    try:
        steps = captures(run, attempt, representative_layout)
        if pod_evidence is not None:
            steps.append(
                Capture("pod-container", IDENTITY_RECORD, lambda: require_home(home, attempt))
            )
    except BaseException:
        attempt.rmdir()
        raise
    for step in steps:
        try:
            step.action()
        except CAPTURE_ERRORS as error:
            failed = CaptureFailed(step, error)
            write_private_json(
                attempt / FAILURE,
                {"capture": step.name, "output": step.output, "error": failed.reason},
            )
            raise failed from error
    try:
        if pod_evidence is not None:
            try:
                share(home, attempt, credentials(run, plan))
            except ValueError as error:
                write_private_json(
                    attempt / FAILURE, {"capture": "share", "output": REFUSED, "error": str(error)}
                )
                raise
        publish(home, attempt, shared=pod_evidence is not None)
    except AlreadyPublished as error:
        write_private_json(
            attempt / FAILURE,
            {
                "capture": "publish",
                "output": PUBLISHED,
                "error": "another attempt published first",
                "published": error.attempt,
            },
        )
        raise
    return attempt / "engine-attestation.json"
