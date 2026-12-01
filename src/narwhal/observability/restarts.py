"""Restart counts of supervised processes, as the supervisor reports them.

On SSH hosts, `narwhal deploy run` starts each sidecar and router as a container that the
restart policy of Docker restarts. It names the container in `NARWHAL_SUPERVISOR_CONTAINER`, so
the process reads the `RestartCount` of its container through the Docker socket. In a Kubernetes
pod, the `restartCount` of each container comes from the pod status.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable

CONTAINER_ENV = "NARWHAL_SUPERVISOR_CONTAINER"
# Seconds a read restart count stays current, so a scrape every few seconds costs one read.
CACHE_S = 15.0


def docker_restarts(container: str) -> int | None:
    """Return the container's `RestartCount`, or None when Docker does not report it."""
    try:
        output = subprocess.run(  # noqa: S603 - fixed argv, the container name is an argument
            ["docker", "inspect", "--format", "{{.RestartCount}}", container],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
        return int(output)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def pod_restarts(pod: dict) -> dict[str, int]:
    """Each container's `restartCount` from a pod object."""
    return {
        str(status["name"]): int(status.get("restartCount", 0))
        for status in pod.get("status", {}).get("containerStatuses") or []
        if "name" in status
    }


class Cached:
    """A reading that refreshes at most once every `CACHE_S` seconds."""

    def __init__(
        self,
        read: Callable[[], dict[str, int]],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._read = read
        self._clock = clock
        self._value: dict[str, int] = {}
        self._at: float | None = None

    def __call__(self) -> dict[str, int]:
        now = self._clock()
        if self._at is None or now - self._at >= CACHE_S:
            try:
                self._value = self._read()
            except (OSError, ValueError, RuntimeError):
                self._value = {}
            self._at = now
        return self._value


def supervisor(process: str) -> Cached | None:
    """Return the restart count of this process's container, when its supervisor names it."""
    container = os.environ.get(CONTAINER_ENV)
    if not container:
        return None

    def read() -> dict[str, int]:
        count = docker_restarts(container)
        return {} if count is None else {process: count}

    return Cached(read)


def render_restarts(supervised: dict[str, int], kubelet: dict[str, int] | None = None) -> list[str]:
    """`narwhal_supervisor_restarts` by process and `narwhal_kubelet_restarts` by container."""
    from .metrics.exposition import metric_lines

    out = metric_lines(
        "narwhal_supervisor_restarts",
        "Times Docker's restart policy restarted this process's container since it was created",
        "gauge",
        [({"process": name}, count) for name, count in sorted(supervised.items())],
    )
    if kubelet is not None:
        out += metric_lines(
            "narwhal_kubelet_restarts",
            "The kubelet's restart count of each container of this engine pod",
            "gauge",
            [({"container": name}, count) for name, count in sorted(kubelet.items())],
        )
    return out
