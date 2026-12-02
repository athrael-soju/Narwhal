"""Turn a backend's direct start into the Helm chart's `directEngines` values."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from narwhal.backends import load as load_backend

from ..launch_engine.engine_set import STATEFULSET, escape
from .direct_start import DirectEngine

SCHEMA = "narwhal.direct-engine-set"
SCHEMA_VERSION = 1
PORT = 8080
MODEL_MOUNT = "/model"
SHARED_MOUNT = "/narwhal-shared"
POD_IP = "$(NARWHAL_POD_IP)"
_CPUS = re.compile(r"([1-9][0-9]*)")


def _cpus(limit: Any) -> int:
    """Whole CPUs of a limit such as 2 or "4". The engine runs one thread on each."""
    found = _CPUS.fullmatch(str(limit))
    if found is None:
        raise ValueError(f"give the CPU limit as whole CPUs, not {limit!r}")
    return int(found.group(1))


def direct_values(
    *,
    backend: str,
    runtime: Mapping[str, Any],
    binary: str,
    model_file: str,
    served_name: str,
    count: int,
    image: str,
    resources: Mapping[str, Mapping[str, Any]],
    model_volume: Mapping[str, Any],
    shared: Mapping[str, str],
    namespace: str,
    service: str = "engines",
    state_claim: str = "narwhal-state",
) -> dict[str, Any]:
    """Return the `directEngines` values of `count` engines of `backend`."""
    if count < 2:
        raise ValueError("a disaggregated fleet needs at least two engines")
    start = load_backend(backend).direct_start()
    engine = DirectEngine(
        model=Path(MODEL_MOUNT) / model_file,
        served_name=served_name,
        host="<pod-ip>",
        port=PORT,
        runtime=dict(runtime),
        shared_dir=Path(SHARED_MOUNT),
        accelerated=False,
        threads=_cpus(resources["limits"]["cpu"]),
    )
    command = [
        POD_IP if part == engine.host else escape(part)
        for part in start.command(Path(binary), engine)
    ]
    environment = start.environment(Path(binary), {})
    return {
        "schema": SCHEMA,
        "schemaVersion": SCHEMA_VERSION,
        "backend": backend,
        "count": count,
        "image": image,
        "command": command,
        "env": [{"name": name, "value": escape(value)} for name, value in environment.items()],
        "port": PORT,
        "resources": {kind: dict(values) for kind, values in resources.items()},
        "modelVolume": dict(model_volume),
        "modelMount": MODEL_MOUNT,
        "sharedMount": SHARED_MOUNT,
        "shared": dict(shared),
        "stateClaim": state_claim,
        "serviceName": service,
        "namespace": namespace,
    }


def fleet_engines(values: Mapping[str, Any], cluster_domain: str = "cluster.local") -> list[dict]:
    """Return the fleet file's engine entries for direct engines, with the first half prefill."""
    count = values["count"]
    domain = f"{values['serviceName']}.{values['namespace']}.svc.{cluster_domain}"
    return [
        {
            "iid": f"n{number}",
            "url": f"http://{STATEFULSET}-{number}.{domain}:{values['port']}",
            "role": "prefill" if number <= count // 2 else "decode",
        }
        for number in range(1, count + 1)
    ]
