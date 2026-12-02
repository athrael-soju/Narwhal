"""Gate Jobs: their commands, spec digest, results, pod failure causes and limits."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from narwhal.contracts import canonical_digest
from narwhal.runtime.kubernetes_api import (
    CONFIG_MAP,
    DEPLOYMENT,
    JOB,
    POD,
    SERVICE,
    STATEFUL_SET,
    Kind,
)

from ...redaction import redact_secrets
from .. import kubernetes_gate, remote
from ..provision.inspection_probe import SHARED
from ..spec import fleet_env
from ..spec.fleet_resource import identity as fleet_resource
from . import objects as kubernetes_objects
from .inputs import STATE

RUNTIME_CHECK_CONTAINER = "runtime-check"
SPEC_ANNOTATION = fleet_resource.qualified("spec-sha256")
INPUT = "/narwhal-input"
ROUTER_COMPONENT = "router"
REMOTE_DIR = "/tmp/narwhal-in"
JOB_SECONDS = {
    "discovery": 1800,
    "prepare": 1800,
    "engine-check": 600,
    "state": 600,
    "pod-evidence": 1200,
    "fabric-probe": 120,
    "transfer-measure": 900,
    "fabric-server": 180,
    "fabric-client": 180,
    "sidecar-verify": 300,
    "finalize-fleet": 600,
    "profile": 7200,
    "calibrate": 3600,
    "preflight": 1800,
    "router-check": 600,
    "key-check": 300,
    "model-fetch": 21600,
}


POLL_SECONDS = 2.0


# The list omits CreateContainerError, because the runtime also gives it for passing causes.
NEVER_STARTS = ("CreateContainerConfigError", "InvalidImageName")
DISRUPTIONS = ("Evicted", "Terminated", "Shutdown", "NodeShutdown", "Preempting")


class GateFailed(remote.StepFailed):
    """A gate Job failed. Exit status 1 is its check's rejection, as on an SSH host."""


class GateOutputError(ValueError):
    """A gate Job's log holds no complete set of returned files."""


class JobReplaced(ValueError):
    """A Job under a gate's name is not the one its attempt created."""


def transient(error: GateFailed) -> bool:
    """Return whether a gate Job failed for a cause that passes by itself."""
    status = getattr(error, "context", {}).get("exit_status")
    return status == 124 or "the Job is gone before it finished" in str(error)


def stage_seconds(env: Mapping[str, str], stage: str) -> float | None:
    """Return the fleet's time limit for `stage` from spec.timeouts, or None when it sets none."""
    for name in (
        "NARWHAL_STAGE_" + re.sub(r"[^A-Z0-9]", "_", stage.upper()) + "_TIMEOUT_SECONDS",
        fleet_resource.TIMEOUT_ENV,
    ):
        value = env.get(name, "")
        if value.isdecimal():
            return float(value)
    return None


@dataclass(frozen=True)
class Limit:
    """The spec.timeouts limit of the stage attempt a thread runs, and when it ends."""

    where: str
    seconds: float
    deadline: float
    evidence: Path


KINDS = {kind.kind: kind for kind in (CONFIG_MAP, SERVICE, STATEFUL_SET, DEPLOYMENT, JOB, POD)}
STOP_ORDER = (
    ROUTER_COMPONENT,
    kubernetes_objects.HAPROXY,
    kubernetes_objects.ENGINE,
    kubernetes_objects.GATE,
)


def kind_of(document: Mapping[str, Any]) -> Kind:
    """Return the kind of an object `kubernetes_objects` built."""
    found = KINDS.get(str(document.get("kind")))
    if found is None or document.get("apiVersion") != found.api_version:
        raise ValueError(f"{document.get('apiVersion')} {document.get('kind')} is no fleet object")
    return found


@dataclass(frozen=True)
class Gate:
    """One gate Job: its kind and command, where it runs, and the files it receives."""

    kind: str
    label: str
    command: Sequence[str]
    node: str | None = None
    files: Mapping[str, bytes] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=dict)
    resources: Mapping[str, str] = field(default_factory=dict)
    image: str | None = None
    runtime_class: str | None = None
    host_network: bool = False
    model_volume: Mapping[str, Any] | None = None
    service_account: bool = False
    plain: bool = False
    state: Mapping[str, bool] = field(default_factory=dict)
    tcp: bool = False
    model_writes: bool = False


@dataclass(frozen=True)
class GateResult:
    """What a finished gate Job left: its log, output, files and pod."""

    name: str
    log: Path
    output: str
    files: Mapping[str, bytes]
    pod: Mapping[str, Any]


TAIL_LINES = 5


def output_tail(output: str) -> str:
    """Return a gate log's last lines of the command's own output, without the files it returns."""
    protocol = (kubernetes_gate.FILE, kubernetes_gate.FILE_GZ, kubernetes_gate.MANIFEST)
    lines = [line for line in output.splitlines() if line.strip() and not line.startswith(protocol)]
    return " | ".join(lines[-TAIL_LINES:]) or "the Job printed nothing else"


def gate_json(result: GateResult, data: bytes | str, what: str, where: str = "cluster") -> Any:
    """Return `data`, the JSON a gate returned as `what`, or raise a failure."""
    try:
        return json.loads(data)
    except ValueError as error:
        raise GateFailed(
            where,
            f"Job {result.name}",
            4,
            f"its {what} is no JSON ({error}); the Job's last lines: {output_tail(result.output)}",
            result.log,
        ) from None


def gate_files(output: str) -> dict[str, bytes]:
    """Return the files a gate's log returns, checked against its last manifest line."""
    manifests = [line for line in output.splitlines() if line.startswith(kubernetes_gate.MANIFEST)]
    if not manifests:
        raise GateOutputError(
            "the Job's log holds no manifest of its files; the log may have been truncated; "
            f"its last lines: {output_tail(output)}"
        )
    try:
        manifest = json.loads(manifests[-1][len(kubernetes_gate.MANIFEST) :])
    except ValueError as error:
        raise GateOutputError(
            f"the Job's manifest of its files is no JSON ({error}); the log may have been "
            f"truncated; its last lines: {output_tail(output)}"
        ) from None
    files = remote.files(output)
    if set(files) != set(manifest):
        missing = sorted(set(manifest) - set(files))
        raise GateOutputError(
            f"the Job's log returns other files than its manifest names: missing {missing}"
        )
    for name, data in files.items():
        entry = manifest[name]
        if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise GateOutputError(f"the Job's log returns {name} other than its manifest records")
    return files


def gate_command(*, inputs: bool, returns: Mapping[str, str], command: Sequence[str]) -> list[str]:
    """Return a Narwhal image's command around `command`: unpack the inputs, return the files."""
    argv = ["python", "-m", "narwhal.deployment.kubernetes_gate", "run"]
    if inputs:
        argv += ["--inputs", f"{INPUT}/{kubernetes_gate.INPUTS}", "--into", "/tmp/narwhal-in"]
    for name, path in returns.items():
        argv += ["--return", f"{name}={path}"]
    return [*argv, "--", *command]


def on_state(path: str) -> str:
    """Return a path in the containers' view of the state volume, as the volume's own path."""
    if not path.startswith(f"{STATE}/"):
        raise ValueError(f"{path} is not on the state volume")
    return path.removeprefix(f"{STATE}/")


def shell(script: str) -> list[str]:
    """Return the argv that runs `script` in `sh` with `set -eu`."""
    return ["sh", "-c", "set -eu\n" + script]


CAUSE = re.compile(r"narwhal(?:-[a-z]+)*: (.+)")
EXITED = re.compile(r"\S+ exited with status [0-9]+")
REPORT_FAIL = "  FAIL  "
RAISED = re.compile(r"(?:[A-Za-z_][\w.]*\.)?[A-Z]\w*(?:Error|Exception): .+")
TOOL_ERROR = re.compile(
    r".*\b(?:cannot|can't|error|failed|denied|not found|no such|refused|invalid|missing|"
    r"unable|fatal|timed out)\b.*",
    re.IGNORECASE,
)


PROTOCOL = re.compile(r"narwhal(?:-[a-z]+)* .*|narwhal(?:-[a-z]+)*")
TOOL_LINE_CHARS = 300


def failure_cause(output: str) -> str | None:
    """Return the failure a gate's log names, or None."""
    lines = output.splitlines()
    causes = [found[1] for line in lines if (found := CAUSE.fullmatch(line))]
    named = [cause for cause in causes if not EXITED.fullmatch(cause)]
    if named:
        return named[-1]
    failed = [line[len(REPORT_FAIL) :].strip() for line in lines if line.startswith(REPORT_FAIL)]
    if failed:
        return "; ".join(failed)
    raised = [line for line in lines if RAISED.fullmatch(line)]
    if raised:
        return raised[-1]
    wrapper = causes[-1] if causes else None
    printed = [
        line.strip()
        for line in lines
        if not PROTOCOL.fullmatch(line) and TOOL_ERROR.fullmatch(line.strip())
    ]
    if wrapper is None or not printed:
        return wrapper
    return f"{_tool_line(printed[-1])} ({wrapper})"


def _tool_line(line: str) -> str:
    """Return a tool's error line as a failure message may carry it.

    The line is printable, has credentials redacted and is at most `TOOL_LINE_CHARS` long.
    """
    text = "".join(ch if ch.isprintable() else "?" for ch in line)
    text = redact_secrets(text)
    if len(text) > TOOL_LINE_CHARS:
        text = text[: TOOL_LINE_CHARS - 3] + "..."
    return text


def status_conditions(obj: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Return an object's status conditions by type."""
    return {c.get("type"): c for c in (obj.get("status") or {}).get("conditions") or []}


def disrupted(pod: Mapping[str, Any]) -> str | None:
    """Return why the cluster ended the pod for its own reasons, or None."""
    status = pod.get("status") or {}
    condition = status_conditions(pod).get("DisruptionTarget") or {}
    if condition.get("status") == "True":
        reason, message = condition.get("reason"), condition.get("message")
    elif status.get("phase") == "Failed" and status.get("reason") in DISRUPTIONS:
        reason, message = status["reason"], status.get("message")
    else:
        return None
    node = (pod.get("spec") or {}).get("nodeName") or "its node"
    name = (pod.get("metadata") or {}).get("name")
    return f"the cluster ended pod {name} on {node}: {reason}: {message or 'no message'}"


def other_pod(uid: str, pod: Mapping[str, Any]) -> bool:
    """Return whether `pod` is not the pod with `uid`."""
    return (pod.get("metadata") or {}).get("uid") != uid


def never_runs(pod: Mapping[str, Any], *, scheduled: bool) -> str | None:
    """Return why a pod will never run by itself, or None."""
    status = pod.get("status") or {}
    if status.get("phase") == "Failed" and status.get("reason") and not disrupted(pod):
        node = (pod.get("spec") or {}).get("nodeName") or "its node"
        return f"the kubelet on {node} refused the pod: {status['reason']}: " + str(
            status.get("message") or "no message"
        )
    containers = [
        *(status.get("initContainerStatuses") or []),
        *(status.get("containerStatuses") or []),
    ]
    for container in containers:
        waiting = (container.get("state") or {}).get("waiting") or {}
        if waiting.get("reason") in NEVER_STARTS:
            return f"container {container.get('name')}: {waiting['reason']}: " + str(
                waiting.get("message") or "no message"
            )
    if scheduled and (cause := unschedulable(pod)):
        return cause
    return None


def refused_check(pod: Mapping[str, Any]) -> str | None:
    """Return why the engine pod's runtime check refused, or None while it has not."""
    for container in (pod.get("status") or {}).get("initContainerStatuses") or []:
        if container.get("name") != RUNTIME_CHECK_CONTAINER:
            continue
        for when in ("state", "lastState"):
            ended = (container.get(when) or {}).get("terminated") or {}
            if ended.get("exitCode", 0) != 0:
                message = str(ended.get("message") or "").strip()
                return "the engine pod's runtime check refused: " + (
                    message.splitlines()[-1] if message else f"exit {ended['exitCode']}"
                )
    return None


def unschedulable(pod: Mapping[str, Any]) -> str | None:
    """Return why the scheduler finds no node for the pod, or None."""
    placed = status_conditions(pod).get("PodScheduled") or {}
    if placed.get("status") != "False" or placed.get("reason") != "Unschedulable":
        return None
    message = str(placed.get("message") or "Unschedulable")
    if "unbound" in message and "PersistentVolumeClaim" in message:
        return None
    return f"no node can schedule the pod: {message}"


POD_PROBE = (
    SHARED
    + r"""
import os, re
from importlib.metadata import distributions

model = model_facts(inputs["model_dir"])
wanted = re.compile(inputs["packages"])
packages = {
    d.metadata["Name"].lower(): d.version
    for d in distributions()
    if wanted.fullmatch(d.metadata["Name"].lower())
}
runtime, gpus, common_devices = gpu_inventory(command)
# The Job's own variables are the image's, apart from the ones the runner set.
environment = image_environment(
    sorted(os.environ.items()),
    tuple(inputs["environment_prefixes"]),
    {*inputs["job_environment"], *inputs["managed_environment"]},
)
print(
    json.dumps(
        {
            **model,
            "packages": packages,
            "runtime": runtime,
            "gpus": gpus,
            "common_devices": common_devices,
            "drivers": driver_identity(command),
            "image_environment": environment,
        }
    )
)
"""
)


def same_gate(live: Mapping[str, Any], desired: Mapping[str, Any]) -> bool:
    """Return whether a Job found under a name is the one `desired` describes."""

    def digest(job: Mapping[str, Any]) -> str | None:
        return (job["metadata"].get("annotations") or {}).get(SPEC_ANNOTATION)

    return digest(desired) is not None and digest(live) == digest(desired)


def finished(job: Mapping[str, Any] | None) -> bool:
    """Whether a Job has completed or failed. A missing Job has finished too."""
    if job is None:
        return True
    return any(
        status_conditions(job).get(kind, {}).get("status") == "True"
        for kind in ("Complete", "Failed")
    )


def fresh(work: str, *names: str) -> str:
    """Return the shell line that removes a gate's outputs from its attempt's work directory first.

    The tools refuse to write over an output.
    """
    return "rm -f -- " + " ".join(shlex.quote(f"{work}/{name}") for name in names) + "\n"


def empty(directory: Path) -> None:
    """Remove what an interrupted attempt wrote in its own directory, without following links."""
    for path in directory.iterdir():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()


def name_fields(error: BaseException) -> None:
    """Make a failure that names SSH deployment variables name the NarwhalFleet fields instead."""
    if error.args and isinstance(error.args[0], str):
        named = fleet_env.fleet_terms(error.args[0])
        if named != error.args[0]:
            error.args = (named, *error.args[1:])


def stamp(job: dict[str, Any], inputs: Mapping[str, Any] | None) -> dict[str, Any]:
    """Annotate a gate Job with the digest of everything it runs."""
    content = (inputs or {}).get("binaryData") or {}, (inputs or {}).get("data") or {}
    digest = canonical_digest(
        {
            "labels": job["metadata"].get("labels") or {},
            "spec": job["spec"],
            "inputs": content,
        }
    )
    job["metadata"].setdefault("annotations", {})[SPEC_ANNOTATION] = digest
    return job
