"""Kubernetes cluster access through the API client or kubectl."""

from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, TypeVar

from narwhal.files import write_private
from narwhal.runtime import kubernetes_api
from narwhal.runtime.kubernetes_api import (
    ApiClient,
    Conflict,
    Kind,
    KubernetesError,
    LogTooLarge,
    NotFound,
    OutcomeUnknown,
    Unavailable,
)

from ..spec.fleet_resource import identity as fleet_resource
from . import objects as kubernetes_objects

NAMESPACE = fleet_resource.NAMESPACE_ENV
CONTEXT = "NARWHAL_KUBERNETES_CONTEXT"
KUBECTL = "NARWHAL_KUBECTL"
LOG_BYTES = kubernetes_api.LOG_MAX_BYTES
_T = TypeVar("_T")

VERBS = {
    "get": ("get",),
    "list": ("list",),
    "create": ("create",),
    "apply": ("create", "patch"),
    "patch": ("patch",),
    "delete": ("delete",),
    "log": ("get",),
}


class Cluster(Protocol):
    """Namespaced object operations of a Kubernetes cluster used by a deployment."""

    namespace: str

    def get(self, kind: Kind, name: str) -> dict[str, Any] | None:
        """Object of a kind by name, or None when it does not exist."""
        ...

    def list(self, kind: Kind, labels: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        """Objects of a kind that carry the labels."""
        ...

    def create(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create an object and return it as stored."""
        ...

    def apply(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create or update an object with server-side apply."""
        ...

    def patch(
        self, kind: Kind, name: str, operations: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Apply JSON patch operations to an object."""
        ...

    def delete(self, kind: Kind, name: str, *, uid: str | None = None) -> bool:
        """Delete an object in the background and return whether one was deleted."""
        ...

    def log(self, pod: str, container: str) -> bytes:
        """Log of one container of a pod."""
        ...


def _typed(kind: Kind, items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [{"apiVersion": kind.api_version, "kind": kind.kind, **dict(item)} for item in items]


class ApiCluster:
    """Cluster reached through the Kubernetes API client."""

    def __init__(self, client: ApiClient) -> None:
        self.client = client
        self.namespace = client.namespace

    def get(self, kind: Kind, name: str) -> dict[str, Any] | None:
        """Object of a kind by name, or None when it does not exist."""
        return self.client.get(kind, name)

    def list(self, kind: Kind, labels: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        """Objects of a kind that carry the labels."""
        return _typed(kind, self.client.list(kind, labels=labels).items)

    def create(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create an object and return it as stored."""
        return self.client.create(kind, obj)

    def apply(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create or update an object with server-side apply."""
        return self.client.apply(kind, obj, force=True)

    def patch(
        self, kind: Kind, name: str, operations: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Apply JSON patch operations to an object."""
        return self.client.patch(kind, name, operations)

    def delete(self, kind: Kind, name: str, *, uid: str | None = None) -> bool:
        """Delete an object in the background and return whether one was deleted."""
        return self.client.delete(kind, name, propagation=kubernetes_objects.BACKGROUND, uid=uid)

    def log(self, pod: str, container: str) -> bytes:
        """Log of one container of a pod."""
        return self.client.log(pod, container=container, limit_bytes=LOG_BYTES)


class Answered:
    """Cluster wrapper that reports each call answered by the API server."""

    def __init__(self, cluster: Cluster, answered: Callable[[], None]) -> None:
        self.cluster = cluster
        self.answered = answered
        self.namespace = cluster.namespace

    def _call(self, call: Callable[[], _T]) -> _T:
        try:
            found = call()
        except KubernetesError as error:
            if error.code and not isinstance(error, Unavailable | OutcomeUnknown):
                self.answered()
            raise
        self.answered()
        return found

    def get(self, kind: Kind, name: str) -> dict[str, Any] | None:
        """Object of a kind by name, or None when it does not exist."""
        return self._call(lambda: self.cluster.get(kind, name))

    def list(self, kind: Kind, labels: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        """Objects of a kind that carry the labels."""
        return self._call(lambda: self.cluster.list(kind, labels))

    def create(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create an object and return it as stored."""
        return self._call(lambda: self.cluster.create(kind, obj))

    def apply(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create or update an object with server-side apply."""
        return self._call(lambda: self.cluster.apply(kind, obj))

    def patch(
        self, kind: Kind, name: str, operations: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Apply JSON patch operations to an object."""
        return self._call(lambda: self.cluster.patch(kind, name, operations))

    def delete(self, kind: Kind, name: str, *, uid: str | None = None) -> bool:
        """Delete an object in the background and return whether one was deleted."""
        return self._call(lambda: self.cluster.delete(kind, name, uid=uid))

    def log(self, pod: str, container: str) -> bytes:
        """Log of one container of a pod."""
        return self._call(lambda: self.cluster.log(pod, container))


class KubectlCluster:
    """Cluster reached through kubectl, with a log file for each call."""

    def __init__(self, env: Mapping[str, str], logs: Path) -> None:
        self.namespace = env.get(NAMESPACE, "")
        self.context = env.get(CONTEXT, "")
        self.kubectl_path = env.get(KUBECTL) or "kubectl"
        self.log_dir = logs
        self._count = 0

    def _call(
        self, argv: list[str], data: bytes | None, timeout: float, *, write: bool
    ) -> tuple[subprocess.CompletedProcess[bytes], Path]:
        self.log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._count += 1
        log = self.log_dir / f"{self._count:03d}-kubectl-{argv[1]}.log"
        try:
            result = subprocess.run(
                argv,
                input=data,
                stdin=None if data is not None else subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            write_private(log, f"$ {shlex.join(argv)}\ntimed out after {timeout:g}s\n".encode())
            raise kubectl_error(argv, 124, "timed out", log, write=write) from None
        write_private(
            log, f"$ {shlex.join(argv)}\nexit {result.returncode}\n".encode() + result.stderr
        )
        return result, log

    def _run(self, argv: list[str], data: str | None, timeout: float, *, write: bool) -> str:
        result, log = self._call(
            argv, None if data is None else data.encode(), timeout, write=write
        )
        stdout = result.stdout.decode(errors="replace")
        if result.returncode:
            cause = result.stderr.decode(errors="replace") or stdout
            raise kubectl_error(argv, result.returncode, cause, log, write=write)
        return stdout

    def kubectl(
        self, *args: str, data: str | None = None, timeout: float = 120, write: bool = False
    ) -> str:
        """Run kubectl in the namespace and context of the fleet and return its output."""
        context = ["--context", self.context] if self.context else []
        argv = [self.kubectl_path, *args[:1], *context, "--namespace", self.namespace, *args[1:]]
        return self._run(argv, data, timeout, write=write)

    @staticmethod
    def _resource(kind: Kind) -> str:
        return f"{kind.plural}.{kind.group}" if kind.group else kind.plural

    def get(self, kind: Kind, name: str) -> dict[str, Any] | None:
        """Object of a kind by name, or None when it does not exist."""
        output = self.kubectl(
            "get", self._resource(kind), name, "--ignore-not-found", "--output", "json"
        )
        return json.loads(output) if output.strip() else None

    def list(self, kind: Kind, labels: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        """Objects of a kind that carry the labels."""
        selector = ",".join(f"{name}={value}" for name, value in sorted((labels or {}).items()))
        args = ["get", self._resource(kind), "--output", "json"]
        if selector:
            args += ["--selector", selector]
        return _typed(kind, json.loads(self.kubectl(*args))["items"])

    def create(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create an object and return it as stored."""
        output = self.kubectl(
            "create", "--filename", "-", "--output", "json", data=json.dumps(obj), write=True
        )
        return dict(json.loads(output))

    def apply(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Create or update an object with server-side apply."""
        output = self.kubectl(
            "apply",
            "--server-side",
            "--force-conflicts",
            f"--field-manager={kubernetes_objects.MANAGER}",
            "--filename",
            "-",
            "--output",
            "json",
            data=json.dumps(obj),
            write=True,
        )
        return dict(json.loads(output))

    def patch(
        self, kind: Kind, name: str, operations: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Apply JSON patch operations to an object."""
        output = self.kubectl(
            "patch",
            self._resource(kind),
            name,
            "--type",
            "json",
            "--patch",
            json.dumps(list(operations)),
            "--output",
            "json",
            write=True,
        )
        return dict(json.loads(output))

    def delete(self, kind: Kind, name: str, *, uid: str | None = None) -> bool:
        """Delete an object in the background and return whether one was deleted."""
        if uid is not None:
            options = {
                "apiVersion": "v1",
                "kind": "DeleteOptions",
                "propagationPolicy": "Background",
                "preconditions": {"uid": uid},
            }
            try:
                self.kubectl(
                    "delete",
                    "--raw",
                    f"{kind.path(self.namespace)}/{name}",
                    "-f",
                    "-",
                    data=json.dumps(options),
                    write=True,
                )
            except NotFound:
                return False
            return True
        output = self.kubectl(
            "delete",
            self._resource(kind),
            name,
            "--ignore-not-found",
            "--wait=false",
            "--cascade=background",
            write=True,
        )
        return bool(output.strip())

    def log(self, pod: str, container: str) -> bytes:
        """Log of one container of a pod."""
        output = self.kubectl(
            "logs", f"pod/{pod}", "--container", container, f"--limit-bytes={LOG_BYTES + 1}"
        )
        data = output.encode()
        if len(data) > LOG_BYTES:
            raise LogTooLarge(0, "LogTooLarge", f"pod {pod} logged more than {LOG_BYTES} bytes")
        return data


def kubectl_error(
    argv: Sequence[str], status: int, cause: str, log: Path, *, write: bool
) -> KubernetesError:
    """Kubernetes error that matches a failed kubectl call."""
    detail = cause.strip().splitlines()[-1] if cause.strip() else "no output"
    message = f"{shlex.join(argv[:3])} exited {status}: {detail}; inspect {log}"
    if "(AlreadyExists)" in cause or "(Conflict)" in cause:
        return Conflict(409, "Conflict", message)
    if "(NotFound)" in cause:
        return NotFound(404, "NotFound", message)
    lost = status == 124 or any(
        text in cause for text in ("Unable to connect", "i/o timeout", "connection refused")
    )
    if lost:
        if write:
            return OutcomeUnknown(0, "OutcomeUnknown", f"{message}; read the object again")
        return Unavailable(0, "Unavailable", message)
    return KubernetesError(status, "KubectlFailed", message)
