"""Instance files of a workstation fleet whose engines start directly from a binary."""

from __future__ import annotations

import copy
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from narwhal import provenance
from narwhal.backends import load as load_backend
from narwhal.config.loading import load as load_fleet
from narwhal.deployment.provision.direct_start import DirectStart
from narwhal.files import digest, write_private

from .template import _check_free_ports

HOST = "127.0.0.1"
MAX_THREADS = 8


def _direct_start(spec: dict) -> DirectStart:
    return load_backend(spec["runtime"]["backend"]).direct_start()


def _ports(spec: dict, count: int) -> tuple[dict[str, int], set[int]]:
    """Router and engine ports of the template, checked for range and collisions."""
    if not 2 <= count <= 8:
        raise ValueError("a development fleet requires 2 to 8 engines")
    ports = {name: spec["ports"][name] for name in ("router", "engine_first")}
    router, first = ports["router"], ports["engine_first"]
    if type(router) is not int or not 1 <= router <= 65535:
        raise ValueError("router port is invalid")
    if type(first) is not int or not 1 <= first <= 65536 - count:
        raise ValueError(f"engine_first cannot fit {count} engine ports")
    used = {router, *range(first, first + count)}
    if len(used) != count + 1:
        raise ValueError(f"template ports collide at {router}")
    return ports, used


def _runtime(spec: dict) -> dict:
    """Runtime section of the template, with its fields checked."""
    runtime = spec["runtime"]
    for name in ("build", "context_tokens", "slots", "memory_mib"):
        if type(runtime.get(name)) is not int or runtime[name] < 1:
            raise ValueError(f"template runtime.{name} must be a positive integer")
    extra = runtime.get("extra_args", [])
    if not isinstance(extra, list) or not all(isinstance(arg, str) for arg in extra):
        raise ValueError("template runtime.extra_args must be a list of strings")
    return runtime


def _cgroup_quota(cgroups: Path, membership: Path) -> float | None:
    """CPU limit of the cgroup of this process in CPUs, or None without a limit."""
    try:
        lines = membership.read_text().splitlines()
    except OSError:
        return None
    limits: list[float] = []
    for line in lines:
        _, controllers, path = line.split(":", 2)
        if controllers == "":
            here = cgroups / path.lstrip("/")
            for directory in (here, *here.parents):
                if not directory.is_relative_to(cgroups):
                    break
                try:
                    quota, period = (directory / "cpu.max").read_text().split()
                except (OSError, ValueError):
                    continue
                if quota != "max":
                    limits.append(int(quota) / int(period))
        elif "cpu" in controllers.split(","):
            for name in ("cpu", "cpu,cpuacct", "cpuacct,cpu"):
                directory = cgroups / name
                try:
                    quota_us = int((directory / "cpu.cfs_quota_us").read_text())
                    period_us = int((directory / "cpu.cfs_period_us").read_text())
                except (OSError, ValueError):
                    continue
                if quota_us > 0 and period_us > 0:
                    limits.append(quota_us / period_us)
                break
    return min(limits) if limits else None


def usable_cpus(
    cgroups: Path = Path("/sys/fs/cgroup"), membership: Path = Path("/proc/self/cgroup")
) -> int:
    """CPUs available to this process under its affinity and its cgroup quota."""
    affinity = getattr(os, "sched_getaffinity", None)
    cpus = len(affinity(0)) if affinity else os.cpu_count() or 1
    quota = _cgroup_quota(cgroups, membership)
    return cpus if quota is None else max(1, min(cpus, math.ceil(quota)))


def _threads(count: int, cpus: int | None = None) -> int:
    """Thread count of each engine when the engines share the usable CPUs."""
    usable = (usable_cpus() if cpus is None else cpus) - 1
    return max(1, min(MAX_THREADS, usable // count))


def _darwin_available_mib(report: str) -> int:
    """Available memory in MiB from `vm_stat`: free, inactive and speculative pages."""
    lines = report.splitlines()
    size = re.search(r"page size of (\d+) bytes", lines[0] if lines else "")
    if size is None:
        raise ValueError("vm_stat reports no page size")
    pages = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        if value.strip().rstrip(".").isdigit():
            pages[name.strip()] = int(value.strip().rstrip("."))
    kinds = ("Pages free", "Pages inactive", "Pages speculative")
    if not all(kind in pages for kind in kinds):
        raise ValueError("vm_stat reports no free, inactive or speculative pages")
    return sum(pages[kind] for kind in kinds) * int(size.group(1)) // (1024 * 1024)


def _available_mib() -> int:
    """Available memory of the host in MiB."""
    if sys.platform == "darwin":
        report = subprocess.run(
            ["/usr/bin/vm_stat"], capture_output=True, text=True, check=True
        ).stdout
        return _darwin_available_mib(report)
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    raise ValueError("/proc/meminfo reports no MemAvailable")


def _model(spec: dict, model_path: Path) -> Path:
    """Model file path, checked against the pinned digest."""
    model = spec["model"]
    path = model_path.expanduser().absolute()
    if not path.is_file():
        raise ValueError(f"model path must name a copy of {model['filename']}")
    if digest(path) != model["sha256"]:
        raise ValueError("model file SHA-256 differs from the pinned model revision")
    return path


def _binary(path: Path) -> Path:
    """Engine binary path, checked as an executable file."""
    binary = path.expanduser().absolute()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError(f"engine binary must name an executable file: {binary}")
    return binary


def materialize(
    output: Path,
    spec: dict,
    *,
    engine_binary: Path | None,
    model_path: Path | None,
    engine_count: int | None,
    port_base: int | None,
    accelerated: bool | None,
    recorded: dict | None = None,
) -> Path:
    """Check the host and write the instance files of engines that start directly."""
    spec = copy.deepcopy(spec)
    if engine_count is not None:
        spec["allocation"]["engine_count"] = engine_count
    if port_base is not None:
        spec["ports"].update(router=port_base, engine_first=port_base + 1)
    count = spec["allocation"]["engine_count"]
    ports, used = _ports(spec, count)
    if engine_binary is None or model_path is None:
        raise ValueError("this template requires an engine binary and a model file")
    binary = _binary(engine_binary)
    runtime = _runtime(spec)
    version = _direct_start(spec).check(binary, runtime)
    model = _model(spec, model_path)
    required, available = count * runtime["memory_mib"], _available_mib()
    if accelerated is False and available < required:
        raise ValueError(
            f"host memory check failed: {available} MiB available, {required} MiB required"
        )
    _check_free_ports(used, HOST)
    fleet: dict[str, Any] = {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": spec["model"]["served_name"],
        "hardware": {
            "accelerator": "local",
            "accelerators_per_engine": 1,
            "tensor_parallel": 1,
        },
        "engines": [
            {
                "iid": f"n{index + 1}",
                "url": f"http://{HOST}:{ports['engine_first'] + index}",
                "role": "prefill" if index < count // 2 else "decode",
            }
            for index in range(count)
        ],
        "slo": spec["slo"],
        "controller": spec["controller"],
        **({"serving": spec["serving"]} if "serving" in spec else {}),
        "profiles": {"path": str(output / "profiles.json")},
        "recovery": {"state_path": str(output / "router-state.json")},
        "engine": {
            "backend": runtime["backend"],
            "first_token_timeout_s": 10.0,
            **(
                {"engine_api_key_env": "NARWHAL_ENGINE_API_KEY"}
                if os.environ.get("NARWHAL_ENGINE_API_KEY")
                else {}
            ),
        },
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="narwhal-dev-check-") as temporary:
        trial = Path(temporary) / "fleet.json"
        trial.write_text(json.dumps(fleet))
        load_fleet(trial)
    output.mkdir(mode=0o700, exist_ok=True)
    written: list[str] = []
    try:
        for name, document in (("template.json", spec), ("fleet.json", fleet)):
            write_private(output / name, json.dumps(document, indent=2) + "\n")
            written.append(name)
        instance = {
            "schema": "narwhal.dev-instance",
            "schema_version": 1,
            "start": "direct",
            "backend": runtime["backend"],
            "engine_binary": str(binary),
            "engine_version": version,
            "model_path": str(model),
            "router_url": f"http://{HOST}:{ports['router']}",
            "ports": ports,
            "engine_count": count,
            "accelerated": accelerated is not False,
            "narwhal_version": provenance.installed_version(),
            "python_executable": sys.executable,
            **(recorded or {}),
        }
        write_private(output / "instance.json", json.dumps(instance, indent=2) + "\n")
    except BaseException:
        for name in written:
            (output / name).unlink(missing_ok=True)
        raise
    return output
