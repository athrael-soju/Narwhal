"""Lifecycle of a workstation fleet: start, status, stop and removal."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx

from narwhal.config import FleetConfig
from narwhal.deployment.launch_engine.backend import launcher
from narwhal.deployment.launch_engine.start import gpu_memory
from narwhal.deployment.pipeline import stages
from narwhal.deployment.provision import native_engine
from narwhal.diagnostics.check.evidence import verify_directed_kv_evidence
from narwhal.engines import host_process
from narwhal.files import digest, replace_private

from .template import (
    _check_free_ports,
    _port_layout,
    check_instance_ports,
    instance_gpus,
    model_files,
    starts_directly,
)

RESUMABLE = ("failed", "starting")
UP = ("launched", "ready")


class LifecycleDocumentError(ValueError):
    """Error for an invalid lifecycle state or process identity document."""

    pass


class LifecycleOperationError(RuntimeError):
    """Error for a lifecycle step that failed."""

    pass


def read(path: Path) -> dict:
    """JSON object read from a file."""
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object: {path}")
    return value


def _validate_identity(identity: dict, path: Path, field: str) -> None:
    if type(identity.get("pid")) is not int or identity["pid"] < 1:
        raise LifecycleDocumentError(f"{path}: {field}.pid must be a positive integer")
    if not isinstance(identity.get("boot_id"), str) or not identity["boot_id"].strip():
        raise LifecycleDocumentError(f"{path}: {field}.boot_id must be a nonempty string")
    if type(identity.get("start_ticks")) is not int or identity["start_ticks"] < 0:
        raise LifecycleDocumentError(f"{path}: {field}.start_ticks must be a nonnegative integer")


def _read_identity(path: Path) -> dict:
    try:
        identity = read(path)
    except ValueError as exc:
        raise LifecycleDocumentError(f"{path}: {exc}") from exc
    _validate_identity(identity, path, "identity")
    return identity


def _read_state(root: Path) -> dict:
    """Lifecycle state of the instance, with its fields checked."""
    path = root / "lifecycle.json"
    try:
        state = read(path)
    except ValueError as exc:
        raise LifecycleDocumentError(f"{path}: {exc}") from exc
    for name, kind in (("run", str), ("phase", str), ("processes", list)):
        if not isinstance(state.get(name), kind):
            raise LifecycleDocumentError(f"{path}: {name} must be {kind.__name__}")
    if "verification" in state and not isinstance(state["verification"], str):
        raise LifecycleDocumentError(f"{path}: verification must be a path string")
    for index, record in enumerate(state["processes"]):
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("name"), str)
            or not isinstance(record.get("identity"), dict)
        ):
            raise LifecycleDocumentError(
                f"{path}: processes[{index}] requires a name string and identity object"
            )
        _validate_identity(record["identity"], path, f"processes[{index}].identity")
    stage_failure = state.get("failure")
    if stage_failure is not None and (
        not isinstance(stage_failure, dict) or not isinstance(stage_failure.get("message"), str)
    ):
        raise LifecycleDocumentError(f"{path}: failure requires a message string")
    return state


def write(path: Path, value: dict) -> None:
    """Replace a file with a JSON document."""
    replace_private(path, json.dumps(value, indent=2) + "\n")


def instance(root: Path) -> dict:
    """Instance settings of a run directory, checked against the Python environment in use."""
    value = read(root / "instance.json")
    if value.get("schema") != "narwhal.dev-instance" or value.get("schema_version") != 1:
        raise ValueError("instance requires narwhal.dev-instance schema version 1")
    if not starts_directly(value):
        check_instance_ports(value, root)
    expected = Path(value["python_executable"])
    current = Path(sys.executable)
    if expected.parent.resolve() != current.parent.resolve() or not expected.samefile(current):
        raise ValueError(
            "run this instance with the Python environment that prepared it with narwhal deploy "
            "run --target local"
        )
    return value


@contextlib.contextmanager
def locked(root: Path) -> Iterator[None]:
    """Hold the lifecycle lock of the instance, and fail when another command holds it."""
    with (root / "lifecycle.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("another lifecycle command owns this instance") from exc
        yield


def _busy(root: Path) -> bool:
    """Whether another command holds the lifecycle lock."""
    try:
        with locked(root):
            return False
    except ValueError:
        return True


def _run(root: Path, module: str, args: list[str], log: str, default_timeout: float = 300) -> None:
    """Run a module as a recorded stage and raise with the last line of its log when it fails."""
    command = [sys.executable, "-u", "-m", module, *args]
    write(root / f"{log}.command.json", {"argv": command})
    result = stages.run(
        command,
        stage=log,
        log=root / f"{log}.log",
        cwd=root,
        default_timeout=default_timeout,
        retain_descendants=log in ("native-start-shared", "native-start"),
    )
    if result.returncode:
        path = root / f"{log}.log"
        lines = path.read_text(errors="replace").strip().splitlines()
        detail = lines[-1] if lines else "empty subprocess output"
        raise LifecycleOperationError(f"{log} exited {result.returncode}: {detail}; inspect {path}")


@contextlib.contextmanager
def memory_samples(run: Path, gpus: list[str], name: str) -> Iterator[None]:
    """Sample the memory of the GPUs into a JSONL file while the block runs."""
    stopped = threading.Event()

    def sample() -> None:
        with (run / f"{name}-memory.jsonl").open("a") as output:
            while True:
                for gpu in gpus:
                    named = {"gpu_uuid": gpu} if len(gpus) > 1 else {}
                    try:
                        row: dict[str, object] = {"time": time.time(), **named, **gpu_memory(gpu)}
                    except (OSError, ValueError, subprocess.SubprocessError) as exc:
                        row = {"time": time.time(), **named, "error": str(exc)}
                    output.write(json.dumps(row) + "\n")
                output.flush()
                if stopped.wait(0.5):
                    return

    thread = threading.Thread(target=sample, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stopped.set()
        thread.join(timeout=20)


def _helper_records(run: Path) -> list[tuple[Path, dict]]:
    """Stage records of the helpers that still run, need recovery or left processes behind."""
    records = []
    for path in sorted(run.rglob("*.stage.json")):
        record = read(path)
        if record.get("status") in {"running", "recovery_required"} or record.get(
            "cleanup", {}
        ).get("surviving_processes"):
            records.append((path, record))
    return records


def _engine_records(run: Path, *, every_attempt: bool) -> list[dict]:
    """Process identities of the engines, from the last launch attempt or from every attempt."""
    from . import launch

    records = []
    for engine, directories in launch.launches(run).items():
        for directory in directories if every_attempt else directories[-1:]:
            path = directory / "native-process.json"
            if path.exists():
                records.append({"name": engine, "identity": _read_identity(path)})
    if not (run / launch.RECORD).exists():
        records.extend(
            {"name": path.parent.name, "identity": _read_identity(path)}
            for path in sorted(run.glob("engine-*/native-process.json"))
        )
    return records


def _stop(root: Path, state: dict) -> None:
    """Stop the helpers and the processes of the fleet and record the teardown."""
    from . import launch

    errors = []
    run = Path(state["run"])
    records = _engine_records(run, every_attempt=True) + list(state.get("processes", []))
    stopped = []
    for path, helper in _helper_records(run):
        try:
            cleanup = stages.recover(path)
            if cleanup["surviving_processes"]:
                errors.append(
                    f"{helper['stage']}: surviving helper PIDs {cleanup['surviving_processes']}"
                )
            else:
                stopped.append("helper:" + helper["stage"])
        except (OSError, ValueError) as error:
            errors.append(f"{helper['stage']}: {error}")
    for record in reversed(records):
        try:
            group = launch.process_group(record["identity"])
            if launch.supervisor(run, record["name"]).stop(group):
                stopped.append(record["name"])
        except (OSError, ValueError) as exc:
            errors.append(f"{record['name']}: {exc}")
    state.update(phase="degraded" if errors else "stopped", stopped=stopped, errors=errors)
    write(root / "lifecycle.json", state)
    write(run / "teardown.json", {"time": time.time(), "stopped": stopped, "errors": errors})
    if errors:
        raise ValueError("; ".join(errors))


def _mark(root: Path) -> str:
    """Name of the marker that lists this run directory among the started fleets."""
    return f"fleet-{hashlib.sha256(str(root).encode()).hexdigest()[:16]}"


def _started_elsewhere(root: Path, record: bool) -> list[Path]:
    """Run directories of the other fleets that are up on this host."""
    try:
        directory = host_process._records()
    except (OSError, ValueError):
        return []
    try:
        others = []
        for entry in os.listdir(directory):
            if not entry.startswith("fleet-") or entry == _mark(root):
                continue
            try:
                flags = os.O_RDONLY | os.O_NOFOLLOW
                with os.fdopen(os.open(entry, flags, dir_fd=directory)) as stream:
                    other = Path(stream.read(4096))
                up_there = _fleet_up(other)
            except (OSError, ValueError, KeyError, TypeError):
                up_there = False
            if up_there:
                others.append(other)
            else:
                with contextlib.suppress(OSError):
                    os.unlink(entry, dir_fd=directory)
        if record:
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
            with os.fdopen(os.open(_mark(root), flags, 0o600, dir_fd=directory), "w") as stream:
                stream.write(str(root))
        return sorted(others)
    except OSError:
        return []
    finally:
        os.close(directory)


def _fleet_up(root: Path) -> bool:
    """Whether the fleet of a run directory is starting or has a live process."""
    if not root.is_dir():
        return False
    if _busy(root):
        return True
    state = json.loads((root / "lifecycle.json").read_text())
    if state["phase"] == "stopped":
        return False
    return any(native_engine.owns_process(record["identity"]) for record in state["processes"])


def check_alone(root: Path, alongside: bool = False) -> None:
    """Refuse to start beside a fleet that is up elsewhere, unless `alongside` allows it."""
    others = _started_elsewhere(root, record=False)
    if others and not alongside:
        raise ValueError(
            f"a fleet is already up in {others[0]}; stop it with narwhal deploy down --target "
            f"local --run {others[0]}, or pass --alongside to start this fleet beside it"
        )


def up(root: Path, alongside: bool = False) -> dict:
    """Start or resume the fleet and return its run and router URL once it is ready."""
    config = instance(root)
    check_alone(root, alongside)
    _started_elsewhere(root, record=True)
    from . import launch

    with locked(root):
        config = instance(root)
        previous = _read_state(root) if (root / "lifecycle.json").exists() else None
        phase = previous["phase"] if previous is not None else "stopped"
        resuming = phase in RESUMABLE
        if phase not in (*RESUMABLE, *UP, "stopped"):
            raise ValueError(
                f"the fleet is {phase}; stop it with narwhal deploy down --target local --run "
                f"{root}"
            )
        spec = read(root / "template.json")
        launch.router_token(root)
        ports = _launch_checks(root, config, spec)
        if previous is not None and (resuming or phase in UP):
            run = Path(previous["run"])
            state = previous
            state.pop("failure", None)
        else:
            _check_free_ports(ports, "127.0.0.1")
            if starts_directly(config):
                _remove_earlier_runs(root, previous)
            run = root / f"run-{uuid.uuid4().hex[:12]}"
            run.mkdir(mode=0o700)
            state = {"schema_version": 1, "run": str(run), "processes": []}
        state["phase"] = "starting"
        state.pop("verification", None)
        write(root / "lifecycle.json", state)
        samples = (
            contextlib.nullcontext()
            if starts_directly(config)
            else memory_samples(run, instance_gpus(config), "up")
        )
        try:
            with samples:
                launch.run(root, run, config, spec, state, resuming)
        except BaseException as error:
            state["phase"] = "failed"
            state["failure"] = {
                "message": str(error) or type(error).__name__,
                "stage": getattr(error, "stage", getattr(error, "run_stage", "startup")),
                "context": getattr(error, "context", {}),
            }
            write(root / "lifecycle.json", state)
            raise
        state["phase"] = "ready"
        evidence = launch.verification(run)
        if evidence is not None:
            state["verification"] = evidence
        write(root / "lifecycle.json", state)
        return {"status": "ready", "run": str(run), "router": config["router_url"]}


def _launch_checks(root: Path, config: dict, spec: dict) -> set[int]:
    """Check the engine binary and model files against the instance and return the fleet ports."""
    if starts_directly(config):
        from . import direct

        start = direct._direct_start(spec)
        binary = direct._binary(Path(config["engine_binary"]))
        if start.check(binary, direct._runtime(spec)) != config["engine_version"]:
            raise ValueError("engine binary changed after the instance was prepared")
        direct._model(spec, Path(config["model_path"]))
        return direct._ports(spec, config["engine_count"])[1]
    launcher(spec["runtime"].get("backend")).check_dev_files(spec["runtime"])
    for path, expected in model_files(spec["model"], Path(config["model_path"])).items():
        if digest(path) != expected:
            raise ValueError(f"model file {path.name} changed after the instance was prepared")
    for name, expected in spec["model"].get("tokenizer_sha256", {}).items():
        if digest(Path(config["model_dir"]) / name) != expected:
            raise ValueError(f"tokenizer file {name} changed after the instance was prepared")
    return _port_layout(spec, config["engine_count"])[1]


def _remove_earlier_runs(root: Path, previous: dict | None) -> None:
    kept = Path(previous["run"]).name if previous is not None else None
    for earlier in root.glob("run-*"):
        if earlier.name == kept:
            continue
        if earlier.is_symlink():
            earlier.unlink()
        elif earlier.is_dir():
            shutil.rmtree(earlier)


def status(root: Path) -> dict:
    """State of the fleet from its processes, its health endpoints and its verification evidence."""
    config = instance(root)
    if not (root / "lifecycle.json").exists():
        return {"status": "stopped"}
    state = _read_state(root)
    run = Path(state["run"])
    if state["phase"] == "starting" and _busy(root):
        return {"status": "starting", "run": str(run)}
    records = _engine_records(run, every_attempt=False) + list(state["processes"])
    live = [r["name"] for r in records if native_engine.owns_process(r["identity"])]
    survivors = {
        r["name"]: sorted(members)
        for r in records
        if r["name"] not in live and (members := native_engine.group_members(r["identity"]))
    }
    helpers = {
        str(path.relative_to(run)): sorted(members)
        for path, record in _helper_records(run)
        if (members := stages.active(record))
    }
    if state["phase"] in ("stopped", "failed") and not live and not survivors and not helpers:
        return {"status": "stopped", "run": str(run)}
    problems = [r["name"] + " process identity expired" for r in records if r["name"] not in live]
    problems.extend(
        f"{name}: surviving group PIDs {pids} require operator inspection"
        for name, pids in survivors.items()
    )
    problems.extend(f"{name}: interrupted helper PIDs {pids}" for name, pids in helpers.items())
    if state.get("failure"):
        problems.append(state["failure"]["message"])
    direct = starts_directly(config)
    if len(live) != (1 if direct else 2) * config["engine_count"] + 1:
        problems.append(
            "owned process count differs from the configured engines and router"
            if direct
            else "owned process count differs from the configured engines, sidecars and router"
        )
    fleet_path = run / "fleet.json"
    if not fleet_path.exists():
        return {
            "status": "degraded",
            "run": str(run),
            "processes": live,
            "surviving_processes": survivors,
            "stage_processes": helpers,
            "problems": problems,
        }
    fleet = read(fleet_path)
    with httpx.Client(timeout=2, trust_env=False) as client:
        for name, url in [
            ("router", config["router_url"]),
            *[(e["iid"], e["url"]) for e in fleet["engines"]],
        ]:
            try:
                client.get(url + "/health").raise_for_status()
            except httpx.HTTPError as exc:
                problems.append(f"{name} health: {exc}")
        try:
            client.get(config["router_url"] + "/ready").raise_for_status()
        except httpx.HTTPError as exc:
            problems.append(f"router readiness: {exc}")
    evidence = state.get("verification")
    if evidence and not direct:
        problems.extend(
            asyncio.run(
                verify_directed_kv_evidence(
                    FleetConfig.load(fleet_path), fleet_path, Path(evidence) / "kv.json"
                )
            )
        )
    phase = "degraded" if problems else ("ready" if evidence else "launched")
    return {
        "status": phase,
        "run": str(run),
        "router": config["router_url"],
        "processes": live,
        "surviving_processes": survivors,
        "stage_processes": helpers,
        "problems": problems,
    }


def down(root: Path) -> dict:
    """Stop the fleet and return its status."""
    instance(root)
    with locked(root):
        if (root / "lifecycle.json").exists():
            _stop(root, _read_state(root))
    return status(root)


def remove(root: Path) -> dict:
    """Stop the fleet and delete its run directory."""
    down(root)
    if not (root / "instance.json").is_file():
        raise ValueError(f"{root} holds no instance")
    shutil.rmtree(root)
    return {"status": "removed", "instance": str(root)}
