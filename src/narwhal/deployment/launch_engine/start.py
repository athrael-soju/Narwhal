from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
import uuid
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from ...engines.host_process import started_at_seconds
from .. import stages
from .backend import cache_capture, plan_launcher
from .check import read_checked, require_checked
from .docker import _docker_owner, container_output, docker, run_runtime_script
from .plan import (
    check_model_files,
    config_files_changed,
    container_options,
    env_file_name,
    launch_headers,
    load,
    model_file_changed,
    read_env,
    remove_kv_events_directory,
)
from .runtime import digest, write_private

# Readiness budget for each engine of a shared start.
READY_SECONDS = 180
# The last lines of a container's output that a failed start keeps.
FAILURE_LOG_LINES = 200
# Docker options that enable the cache capture hook in a serving container.
CONTAINER_CAPTURE_ENV = (
    "--env",
    "NARWHAL_CAPTURE_CACHE=1",
    "--env",
    "NARWHAL_CACHE_PLAN=/narwhal-hooks/launch.json",
    "--env",
    "NARWHAL_CACHE_OUTPUT=/tmp/narwhal-cache-layout.json",
)
# What later stages write into a launch directory from the engine its start recorded: the live
# cache layout, a sizing run's layout, and the attestation attempts and the published attempt.
# Once one exists, the directory's engine has given evidence, and its start stays.
USED_RECORDS = (
    "cache-layout.json",
    "cache-layout.pending.json",
    "cache-probe.id",
    "attestation",
    "published-attestation.json",
)
# Where `release_unrecorded` keeps the start records of a start it took back, by container ID.
RELEASED = "released-starts"


def _create_container(run: Path, plan: dict) -> str:
    require_checked(run, plan)
    capture = cache_capture(plan_launcher(plan)) is not None
    if capture and digest(run / "hook/sitecustomize.py") != plan["cache_capture_sha256"]:
        raise ValueError("cache capture hook changed; prepare a fresh launch plan")
    if digest(run / "hook/launch_engine.py") != plan["launcher_sha256"]:
        raise ValueError("cache capture launcher changed; prepare a fresh launch plan")
    if digest(run / "hook/launch.json") != digest(run / "launch.json"):
        raise ValueError("cache capture plan changed; prepare a fresh launch plan")
    if changed := config_files_changed(run, plan):
        raise ValueError(f"engine configuration {changed} changed; prepare a fresh launch plan")
    if model_file_changed(plan):
        raise ValueError("model file changed; prepare a fresh launch plan")
    check_model_files(plan)
    if (run / "container.id").exists():
        raise ValueError("launch already has a container; inspect its recorded ID before recovery")
    cid = docker(
        [
            "create",
            "--name",
            plan["name"],
            *container_options(plan),
            *(CONTAINER_CAPTURE_ENV if capture else ()),
            "--entrypoint",
            "python3",
            plan["image"],
            *plan["args"],
        ],
        run,
        "launch.log",
    )
    if not re.fullmatch(r"[0-9a-f]{64}", cid):
        raise ValueError("Docker returned an invalid container ID; inspect launch.log")
    return cid


def record_container_start(run: Path, cid: str, started_at: str) -> None:
    """Record the container's State.StartedAt. Attestation refuses a container started again."""
    record = {"container_id": cid, "started_at": started_at}
    write_private(run / "container-start.json", json.dumps(record, indent=2) + "\n")


def used_records(run: Path) -> list[str]:
    """Return the records in `run` that a later stage wrote from its started engine."""
    return [name for name in USED_RECORDS if (run / name).exists()]


def release_unrecorded(run: Path, plan: dict) -> None:
    """Take back a start of `run` that no deployment run recorded, so the plan starts again.

    The caller vouches that it recorded no engine from this directory. An interrupted start can
    leave a container with or without `container.id`, so every container of this directory
    that carries the plan's name goes, with the one `container.id` names. Once they are gone,
    the start records move to `released-starts/<container ID>/`. A directory whose engine
    gave a later stage evidence keeps its start: that evidence names the engine.
    """
    if used := used_records(run):
        raise ValueError(
            f"{used[0]} holds evidence of this launch directory's engine; prepare a fresh "
            "launch directory"
        )
    record = run / "container.id"
    cid = record.read_text().strip() if record.exists() else ""
    if record.exists() and not re.fullmatch(r"[0-9a-f]{64}", cid):
        raise ValueError("container.id does not hold a container ID; inspect it before recovery")
    if not cid and (run / "container-start.json").exists():
        raise ValueError("container-start.json names no container.id; inspect it before recovery")
    owned = docker(
        [
            "ps",
            "-aq",
            "--no-trunc",
            "--filter",
            f"label=io.narwhal.launch={_docker_owner(run)}",
            "--filter",
            f"name=^/{plan['name']}$",
        ],
        run,
        "launch.log",
    )
    targets = set(owned.split()) | ({cid} if cid else set())
    present = set(docker(["ps", "-aq", "--no-trunc"], run, "launch.log").split()) & targets
    if present:
        docker(["rm", "--force", *sorted(present)], run, "launch.log")
        left = set(docker(["ps", "-aq", "--no-trunc"], run, "launch.log").split()) & present
        if left:
            raise ValueError(f"container {min(left)} survived its removal; inspect launch.log")
    remove_kv_events_directory(plan)
    if not cid:
        return
    released = run / RELEASED / cid
    released.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("container-start.json", "container.id"):
        if (run / name).exists():
            (run / name).rename(released / name)
    print(f"{plan['role']}: removed container {cid}, which an unrecorded start left.")


def start(
    run: Path, plan: dict, ready_seconds: int | None = None, *, replace_unrecorded: bool = False
) -> None:
    """Start the plan's container. With `ready_seconds`, wait that long for its `/health`.

    With `replace_unrecorded`, first take back a start of `run` that its caller never recorded.
    """
    if replace_unrecorded:
        require_checked(run, plan)
        release_unrecorded(run, plan)
    cid = _create_container(run, plan)
    write_private(run / "container.id", cid + "\n")
    docker(["start", cid], run, "launch.log")
    started_at = docker(["inspect", "--format", "{{.State.StartedAt}}", cid], run, "launch.log")
    record_container_start(run, cid, started_at)
    if ready_seconds is None:
        print("Container started; follow its logs and verify the HTTP endpoints.")
        return
    wait_ready(run, plan, cid, ready_seconds)
    print(f"{plan['role']}: container started and its health endpoint answered.")


def print_output(run: Path, plan: dict) -> None:
    """Print the last FAILURE_LOG_LINES lines of the output of the container `start` recorded.

    The launch's credentials are redacted.
    """
    cid = (run / "container.id").read_text().strip()
    if not re.fullmatch(r"[0-9a-f]{64}", cid):
        raise ValueError("container.id does not hold a container ID")
    print(container_output(run, plan, cid, "--tail", str(FAILURE_LOG_LINES)), end="")


def gpu_memory(gpu_uuid: str) -> dict[str, int]:
    executable = shutil.which("nvidia-smi") or "/usr/lib/wsl/lib/nvidia-smi"
    result = subprocess.run(
        [
            executable,
            "--query-gpu=uuid,memory.used,memory.total",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode:
        raise ValueError(f"GPU memory inspection failed: {result.stderr.strip()}")
    for line in result.stdout.splitlines():
        fields = [item.strip() for item in line.split(",")]
        if len(fields) == 3 and fields[0] == gpu_uuid:
            used, total = map(int, fields[1:])
            if not 0 <= used <= total or total == 0:
                break
            return {"used_mib": used, "total_mib": total}
    raise ValueError(f"GPU memory inspection did not find usable device {gpu_uuid}")


def validate_shared_gpu(run: Path, plan: dict) -> None:
    values = read_env(run / env_file_name(plan))
    selected = values.get("CUDA_VISIBLE_DEVICES", "")
    expected = plan["shared_device"]["gpu_uuid"]
    if selected == expected:
        return
    if not (
        re.fullmatch(r"[0-9]+", selected)
        or (selected.startswith("GPU-") and expected.startswith(selected))
    ):
        raise ValueError(
            f"{plan['role']}: CUDA_VISIBLE_DEVICES={selected!r} differs from shared GPU {expected}"
        )
    # CUDA ordinals resolve in the serving runtime. NVML indices can use another order.
    script = """import torch
from uuid import UUID
if torch.cuda.device_count() != 1:
    raise ValueError('shared launch requires exactly one visible CUDA device')
device = torch.cuda.get_device_properties(0)
print('NARWHAL_SHARED_GPU=GPU-' + str(UUID(bytes=bytes(device.uuid.bytes))))
"""
    output = run_runtime_script(run, plan, script, [], f"shared-gpu-{uuid.uuid4().hex}.log")
    prefix = "NARWHAL_SHARED_GPU="
    observed = [
        line.removeprefix(prefix) for line in output.splitlines() if line.startswith(prefix)
    ]
    if observed != [expected]:
        raise ValueError(
            f"{plan['role']}: CUDA_VISIBLE_DEVICES={selected!r} resolved to {observed!r}, "
            f"expected shared GPU {expected}"
        )


def validate_shared_runs(
    runs: list[Path], *, backend: str = "container"
) -> list[tuple[Path, dict]]:
    if backend not in {"container", "native"}:
        raise ValueError(f"unsupported engine launch backend: {backend}")
    if not 2 <= len(runs) <= 8 or len(set(runs)) != len(runs):
        raise ValueError("shared GPU start requires two to eight distinct launch directories")
    selected = [(run, load(run)) for run in runs]
    group = selected[0][1].get("shared_device")
    if not group:
        raise ValueError("shared GPU start requires a declared device allocation")
    allowance = Decimal(str(group["device_allowance"]))
    total = Decimal(0)
    for run, plan in selected:
        if (plan.get("backend") or "container") != backend:
            raise ValueError(f"{plan['role']}: launch backend differs from requested startup")
        if backend == "container":
            require_checked(run, plan)
        else:
            checked = read_checked(run)
            if (
                checked.get("backend") != "native"
                or checked.get("plan_sha256") != digest(run / "launch.json")
                or checked.get("python_executable") != plan["python_executable"]
            ):
                raise ValueError(
                    f"{plan['role']}: native runtime check differs from the launch plan"
                )
        shared = plan.get("shared_device")
        if not shared or any(
            shared[key] != group[key] for key in ("group", "gpu_uuid", "device_allowance")
        ):
            raise ValueError(f"{plan['role']}: shared GPU identity or allowance differs")
        validate_shared_gpu(run, plan)
        total += Decimal(str(shared["gpu_memory_utilization"]))
        if any(
            (run / name).exists()
            for name in ("shared-start.json", "container.id", "native-process.json")
        ):
            raise ValueError(
                f"{plan['role']}: launch directory already has a startup record or engine"
            )
    distinct_roles_and_ports(selected)
    if total > allowance:
        raise ValueError(f"shared GPU budgets total {total} above allowance {allowance}")
    return selected


def distinct_roles_and_ports(selected: list[tuple[Path, dict]]) -> None:
    """Refuse plans that repeat an engine role or a port."""
    ports: dict[int, str] = {}
    roles: set[str] = set()
    for _, plan in selected:
        role = plan["role"]
        if role in roles:
            raise ValueError(f"{role}: duplicate engine role in one start")
        roles.add(role)
        for label, port in (
            ("engine", urlsplit(plan["endpoint"]).port),
            ("attestation", plan["attestation_port"]),
            (plan_launcher(plan).side_channel, plan["side_channel_port"]),
        ):
            if port in ports:
                raise ValueError(f"{role} {label} port {port} collides with {ports[port]}")
            ports[port] = f"{role} {label}"


def _answering_process(run: Path, plan: dict, state: dict) -> str:
    """Return why the process that answered the engine's endpoint is not the container's, or "".

    An endpoint answers for whichever process holds its port, such as an engine left running
    from an earlier start. Where the backend publishes its process start in /metrics, as the
    probe and the attestation read it, that start must be the container's.
    """
    # The evidence module imports the native engine start, which imports this module.
    from ..attestation_contract.evidence import CONTAINER_START_TOLERANCE_S

    process_start = plan_launcher(plan).live_probe.process_start
    if process_start is None:
        return ""
    request = Request(plan["endpoint"].rstrip("/") + "/metrics")
    for name, value in (launch_headers(run, plan) or {}).items():
        request.add_header(name, value)
    try:
        with urlopen(request, timeout=5) as response:
            started = process_start(response.read().decode())
    except (OSError, ValueError) as error:
        return f"its /metrics names no process start: {error}"
    container = started_at_seconds(state["StartedAt"])
    if abs(started - container) > CONTAINER_START_TOLERANCE_S:
        return (
            f"the process that answered started at {started}, not with the container at "
            f"{container}; another process holds the engine port"
        )
    return ""


_EXCEPTION = re.compile(r"\b[A-Z]\w*(?:Error|Exception): .+")


def exit_cause(logs: str) -> str:
    """Return the engine's last exception line, as the cause a stage reports for a failure.

    A warning printed at shutdown can follow the exception, and a wrapper that only points back
    at it ("See root cause above") can too, so neither is the cause.
    """
    for line in reversed(logs.splitlines()):
        found = _EXCEPTION.search(line)
        if found and "root cause above" not in found.group():
            return found.group().strip()
    return ""


def wait_ready(run: Path, plan: dict, cid: str, seconds: int) -> None:
    """Wait for the container's own engine to answer `/health`.

    The container must still run after the answer, and the answering process must be the
    container's.
    """
    deadline = time.monotonic() + seconds
    url = plan["endpoint"].rstrip("/") + "/health"
    other = ""

    def inspect() -> dict:
        state = json.loads(
            docker(["inspect", "--format", "{{json .State}}", cid], run, "launch.log")
        )
        if not state.get("Running"):
            logs = container_output(run, plan, cid, "--tail", str(FAILURE_LOG_LINES))
            message = f"{plan['role']}: container exited {state.get('ExitCode')}: {logs[-2000:]}"
            cause = exit_cause(logs)
            raise ValueError(f"{message}\n{plan['role']}: {cause}" if cause else message)
        return state

    while time.monotonic() < deadline:
        inspect()
        try:
            with urlopen(url, timeout=2) as response:
                healthy = response.status == 200
        except (OSError, ValueError):
            healthy = False
        if healthy:
            other = _answering_process(run, plan, inspect())
            if not other:
                return
        time.sleep(2)
    if other:
        raise ValueError(f"{plan['role']}: the health endpoint answered, but {other}")
    raise ValueError(f"{plan['role']}: health endpoint did not respond within {seconds}s")


def _rollback_shared_containers(
    started: list[tuple[Path, str, dict]],
    cause: str,
    removed: set[str] | None = None,
) -> list[str]:
    errors = []
    for run, cid, record in reversed(started):
        record["status"] = "failed"
        record.setdefault("error", f"shared startup rolled back: {cause}")
        try:
            if cid not in (removed or set()):
                docker(["rm", "--force", cid], run, "launch.log")
            record["cleanup_status"] = "removed"
        except (OSError, ValueError, subprocess.SubprocessError) as cleanup_error:
            record.update(cleanup_status="failed", cleanup_error=str(cleanup_error))
            errors.append(f"{record['role']} ({cid}): {cleanup_error}")
        try:
            pending = run / f".shared-start-{uuid.uuid4().hex}.json"
            write_private(pending, json.dumps(record, indent=2) + "\n")
            pending.replace(run / "shared-start.json")
        except OSError as evidence_error:
            errors.append(f"{record['role']}: cleanup record failed: {evidence_error}")
    return errors


def start_shared(runs: list[Path], ready_seconds: int) -> None:
    selected = validate_shared_runs(runs)
    gpu_uuid = selected[0][1]["shared_device"]["gpu_uuid"]
    started: list[tuple[Path, str, dict]] = []
    baseline_used: int | None = None
    try:
        for run, plan in selected:
            role = plan["role"]
            shared = plan["shared_device"]
            before = gpu_memory(gpu_uuid)
            if baseline_used is None:
                baseline_used = before["used_mib"]
            budget_mib = Decimal(str(shared["gpu_memory_utilization"])) * before["total_mib"]
            allowance = Decimal(str(shared["device_allowance"])) * before["total_mib"]
            record = {
                "role": role,
                "backend": "container",
                "shared_device": shared,
                "ucx_tls": plan["ucx_tls"],
                "plan_sha256": digest(run / "launch.json"),
                "gpu_before": before,
                "gpu_baseline_used_mib": baseline_used,
                "budget_mib": float(budget_mib),
                "device_allowance_mib": float(allowance),
            }
            try:
                if Decimal(before["total_mib"] - before["used_mib"]) < budget_mib:
                    raise ValueError(
                        f"{role}: free GPU memory is below its {budget_mib} MiB allocation"
                    )
                cid = _create_container(run, plan)
                # Ownership is recorded before any filesystem or Docker start failure.
                started.append((run, cid, record))
                record["container_id"] = cid
                write_private(run / "container.id", cid + "\n")
                docker(["start", cid], run, "launch.log")
                wait_ready(run, plan, cid, ready_seconds)
                state = json.loads(
                    docker(["inspect", "--format", "{{json .State}}", cid], run, "launch.log")
                )
                command = json.loads(
                    docker(["inspect", "--format", "{{json .Config.Cmd}}", cid], run, "launch.log")
                )
                image_id = docker(["inspect", "--format", "{{.Image}}", cid], run, "launch.log")
                checked = read_checked(run)
                if (
                    not state.get("Running")
                    or type(state.get("Pid")) is not int
                    or state["Pid"] < 1
                    or command != plan["args"]
                    or image_id != checked["image_id"]
                ):
                    raise ValueError(f"{role}: live process, image or arguments differ from plan")
                record_container_start(run, cid, state["StartedAt"])
                after = gpu_memory(gpu_uuid)
                aggregate_delta = after["used_mib"] - baseline_used
                record.update(
                    status="running",
                    process_id=state["Pid"],
                    image_id=image_id,
                    engine_args=command,
                    gpu_after=after,
                    observed_delta_mib=after["used_mib"] - before["used_mib"],
                    aggregate_delta_mib=aggregate_delta,
                )
                if Decimal(aggregate_delta) > allowance:
                    raise ValueError(
                        f"observed shared GPU use {aggregate_delta} MiB above the "
                        f"{baseline_used} MiB baseline exceeds the {allowance} MiB device allowance"
                    )
            except (
                OSError,
                ValueError,
                subprocess.SubprocessError,
                stages.StageCancelled,
            ) as error:
                record.update(status="failed", error=str(error))
                if isinstance(error, (stages.StageTimeout, stages.StageCancelled)):
                    record.update(failure_stage=error.stage, failure_context=error.context)
                if "gpu_after" not in record:
                    try:
                        record["gpu_after"] = gpu_memory(gpu_uuid)
                    except (OSError, ValueError, subprocess.SubprocessError) as inspection_error:
                        record["gpu_after_error"] = str(inspection_error)
                write_private(run / "shared-start.json", json.dumps(record, indent=2) + "\n")
                if isinstance(error, (stages.StageTimeout, stages.StageCancelled)):
                    raise
                raise ValueError(
                    f"{role}: shared GPU start failed at {before['used_mib']}/"
                    f"{before['total_mib']} MiB used, {budget_mib} MiB budget: {error}"
                ) from error
            write_private(run / "shared-start.json", json.dumps(record, indent=2) + "\n")
            print(f"{role}: ready on {gpu_uuid}; {record['gpu_after']['used_mib']} MiB used")
    except (OSError, ValueError, subprocess.SubprocessError, stages.StageCancelled) as error:
        removed = set()
        if isinstance(error, (stages.StageTimeout, stages.StageCancelled)):
            removed.update(error.context.get("docker_reconciliation", {}).get("removed", []))
        cleanup_errors = _rollback_shared_containers(started, str(error), removed)
        if cleanup_errors:
            if isinstance(error, (stages.StageTimeout, stages.StageCancelled)):
                error.context["container_cleanup_errors"] = cleanup_errors
                raise
            raise ValueError(
                f"{error}; container cleanup failed: {'; '.join(cleanup_errors)}"
            ) from error
        raise
