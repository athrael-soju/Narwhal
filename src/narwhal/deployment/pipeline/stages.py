"""Supervised local stage commands with time budgets, cancellation and process cleanup."""

from __future__ import annotations

import contextlib
import ctypes
import json
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path

from narwhal import processes
from narwhal.files import replace_private


def write_evidence(path: Path, record: dict) -> None:
    """Write an evidence record as a private JSON file."""
    replace_private(path, json.dumps(record, indent=2) + "\n")


class StageTimeout(ValueError):
    """Stage command that exhausted its time budget."""

    def __init__(self, stage: str, context: dict):
        self.stage = stage
        self.context = context
        detail = context.get("release_error") or f"exhausted {context['budget_seconds']:g}s"
        super().__init__(f"{stage} {detail}; inspect {context['evidence']}; {context['recovery']}")


class StageCancelled(KeyboardInterrupt):
    """Stage command cancelled by an interrupt."""

    def __init__(self, stage: str, context: dict):
        self.stage = stage
        self.context = context
        super().__init__(f"{stage} cancelled; inspect {context['evidence']}")


def seconds(name: str, default: float, environ: Mapping[str, str] | None = None) -> float:
    """Positive duration in seconds from an environment variable, or the default.

    The variable is read from `environ`, and from the process environment without one.
    """
    value = float((os.environ if environ is None else environ).get(name, default))
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return value


@contextlib.contextmanager
def cancellation() -> Iterator[None]:
    """Turn SIGTERM into KeyboardInterrupt on the main thread."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGTERM)

    def interrupt(signum: int, frame: object) -> None:
        raise KeyboardInterrupt(f"signal {signum}")

    signal.signal(signal.SIGTERM, interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@contextlib.contextmanager
def _reaper() -> Iterator[None]:
    """Make this process the reaper of its orphaned descendants."""
    libc = ctypes.CDLL(None, use_errno=True)
    previous = ctypes.c_int()
    # prctl option 36 is PR_SET_CHILD_SUBREAPER and option 37 is PR_GET_CHILD_SUBREAPER.
    if libc.prctl(37, ctypes.byref(previous), 0, 0, 0) or libc.prctl(36, 1, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "could not enable helper child reaping")
    try:
        yield
    finally:
        libc.prctl(36, previous.value, 0, 0, 0)


def _discover(owned: dict[int, int], leader: int) -> dict[int, processes.Stat]:
    """Add the children and group members of the owned processes and return those that exist."""
    running = processes.table()
    leader_matches = leader not in owned or (
        leader in running and running[leader].start_ticks == owned[leader]
    )
    group_anchored = leader_matches or any(
        pid in running and running[pid].start_ticks == ticks and running[pid].group == leader
        for pid, ticks in owned.items()
    )
    while True:
        added = {
            pid: values.start_ticks
            for pid, values in running.items()
            if pid not in owned
            and (
                (values.group == leader and group_anchored)
                or (
                    values.parent in owned
                    and values.parent in running
                    and running[values.parent].start_ticks == owned[values.parent]
                )
            )
        }
        if not added:
            break
        owned.update(added)
    return {pid: row for pid, row in running.items() if owned.get(pid) == row.start_ticks}


def _signal(owned: dict[int, int], sig: signal.Signals) -> None:
    for pid, ticks in owned.items():
        try:
            descriptor = os.pidfd_open(pid)
        except ProcessLookupError:
            continue
        try:
            if processes.stat(pid).start_ticks == ticks:
                signal.pidfd_send_signal(descriptor, sig)
        except (OSError, ValueError):
            pass
        finally:
            os.close(descriptor)


def _cleanup(
    child: subprocess.Popen | None,
    owned: dict[int, int],
    grace: float,
    kill: float,
    *,
    leader: int | None = None,
    hold_leader: bool = False,
) -> dict:
    """Stop the processes of a stage with SIGTERM, then SIGKILL, and report the survivors."""
    leader = child.pid if child is not None else leader
    assert leader is not None
    started = time.monotonic()
    escalated = False
    deadline = started + grace
    signalled: set[int] = set()
    leader_only = False
    while True:
        members = _discover(owned, leader)
        if child is not None:
            child.poll()
        for pid, row in members.items():
            if (child is None or pid != child.pid) and not row.running:
                with contextlib.suppress(ChildProcessError):
                    os.waitpid(pid, os.WNOHANG)
        live = {pid: row.start_ticks for pid, row in members.items() if row.running}
        if not live:
            break
        if hold_leader and set(live) == {leader}:
            if leader_only:
                _signal(live, signal.SIGKILL)
            leader_only = True
        else:
            leader_only = False
        now = time.monotonic()
        if now >= deadline:
            if escalated:
                if hold_leader and leader in live:
                    _signal({leader: live[leader]}, signal.SIGKILL)
                break
            escalated = True
            deadline = now + kill
            signalled.clear()
        targets = {
            pid: ticks
            for pid, ticks in live.items()
            if pid not in signalled and not (hold_leader and escalated and pid == leader)
        }
        _signal(targets, signal.SIGKILL if escalated else signal.SIGTERM)
        signalled.update(targets)
        time.sleep(0.02)
    if child is not None:
        child.poll()
    survivors = {
        pid: row.start_ticks for pid, row in _discover(owned, leader).items() if row.running
    }
    return {
        "elapsed_seconds": time.monotonic() - started,
        "escalated": escalated,
        "surviving_processes": survivors,
    }


def active(record: dict) -> dict[int, int]:
    """Recorded processes of a stage that still run in the current boot."""
    if record.get("boot_id") != processes.boot_id():
        return {}
    running = processes.table()
    return {
        int(pid): ticks
        for pid, ticks in record.get("processes", {}).items()
        if int(pid) in running
        and running[int(pid)].start_ticks == ticks
        and running[int(pid)].running
    }


def recover(path: Path) -> dict:
    """Stop the processes left by an interrupted stage command and record the cleanup."""
    record = json.loads(path.read_text())
    owned = {int(pid): ticks for pid, ticks in record.get("processes", {}).items()}
    owned.setdefault(record["pid"], -1)
    cleanup = (
        _cleanup(
            None,
            owned,
            seconds("NARWHAL_STAGE_CLEANUP_GRACE_SECONDS", 10),
            seconds("NARWHAL_STAGE_KILL_GRACE_SECONDS", 5),
            leader=record["pid"],
            hold_leader=record.get("supervisor", False),
        )
        if active(record)
        else {"surviving_processes": {}}
    )
    record.update(
        status="recovery_required" if cleanup["surviving_processes"] else "recovered",
        recovery_cleanup=cleanup,
        recovered_at=time.time(),
    )
    write_evidence(path, record)
    return cleanup


def cancel(child: subprocess.Popen, *, stage: str, evidence: Path) -> dict:
    """Stop a child and its descendants and record the cancellation."""
    owned: dict[int, int] = {}
    with _reaper():
        cleanup = _cleanup(
            child,
            owned,
            seconds("NARWHAL_STAGE_CLEANUP_GRACE_SECONDS", 10),
            seconds("NARWHAL_STAGE_KILL_GRACE_SECONDS", 5),
        )
    write_evidence(
        evidence,
        {
            "stage": stage,
            "pid": child.pid,
            "processes": owned,
            "boot_id": processes.boot_id(),
            "status": "cancelled",
            "cleanup": cleanup,
        },
    )
    return cleanup


def run(
    command: list[str],
    *,
    stage: str,
    log: Path,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    default_timeout: float = 300,
    retain_descendants: bool = False,
    environ: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a stage command under a supervisor with a time budget and return its result.

    The budget is `timeout`, or else the stage time limit variables of `environ`. `environ`
    also holds the grace periods of the stop, and defaults to the process environment. `env`
    is the environment of the command.
    """
    if timeout is not None:
        budget = timeout
    else:
        default = seconds("NARWHAL_STAGE_TIMEOUT_SECONDS", default_timeout, environ)
        override = "NARWHAL_STAGE_" + re.sub(r"[^A-Z0-9]", "_", stage.upper()) + "_TIMEOUT_SECONDS"
        budget = seconds(override, default, environ)
    grace = seconds("NARWHAL_STAGE_CLEANUP_GRACE_SECONDS", 10, environ)
    kill = seconds("NARWHAL_STAGE_KILL_GRACE_SECONDS", 5, environ)
    if not math.isfinite(budget) or budget <= 0:
        raise ValueError("stage timeout must be finite and positive")
    log = log.resolve()
    token = uuid.uuid4().hex[:12]
    evidence = log.with_name(f"{log.name}.{token}.stage.json")
    stdout_path = log.with_name(f"{log.name}.{token}.stdout")
    stderr_path = log.with_name(f"{log.name}.{token}.stderr")
    result_path = log.with_name(f"{log.name}.{token}.result.json")
    release_path = log.with_name(f"{log.name}.{token}.release")
    start_path = log.with_name(f"{log.name}.{token}.start")
    context: dict = {
        "stage": stage,
        "supervisor": True,
        "boot_id": processes.boot_id(),
        "started_at": time.time(),
        "budget_seconds": budget,
        "cleanup_grace_seconds": grace,
        "kill_grace_seconds": kill,
        "argv": command,
        "evidence": str(evidence),
        "stdout": str(stdout_path),
        "stderr": str(stderr_path),
        "recovery": "check narwhal deploy status, or stop the fleet with narwhal deploy down",
    }
    started = time.monotonic()
    failure: type[StageTimeout] | type[StageCancelled] | None = None
    child = None
    returncode: int | None = None
    release_failure: OSError | None = None
    owned: dict[int, int] = {}
    with _reaper(), cancellation():
        with contextlib.ExitStack() as stack:
            outputs = [
                stack.enter_context(
                    os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w")
                )
                for path in (stdout_path, stderr_path)
            ]
            try:
                child = subprocess.Popen(
                    [
                        sys.executable,
                        str(Path(__file__).with_name("stage_worker.py")),
                        str(result_path),
                        str(release_path),
                        str(start_path),
                        str(os.getpid()),
                        str(grace),
                        str(kill),
                        *command,
                    ],
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=outputs[0],
                    stderr=outputs[1],
                    start_new_session=True,
                )
                _discover(owned, child.pid)
                context.update(pid=child.pid, processes=owned, status="running")
                write_evidence(evidence, context)
                start_path.touch(mode=0o600)
                while child.poll() is None:
                    previous_count = len(owned)
                    _discover(owned, child.pid)
                    if len(owned) != previous_count:
                        write_evidence(evidence, context)
                    if result_path.exists():
                        returncode = json.loads(result_path.read_text())["returncode"]
                        break
                    if time.monotonic() - started >= budget:
                        failure = StageTimeout
                        break
                    time.sleep(min(0.02, budget))
            except KeyboardInterrupt:
                failure = StageCancelled
            finally:
                if child is not None and retain_descendants and returncode == 0 and not failure:
                    try:
                        release_path.touch(mode=0o600)
                        child.wait(timeout=kill)
                    except OSError as error:
                        release_failure = error
                        context["release_error"] = str(error)
                    except KeyboardInterrupt:
                        failure = StageCancelled
                    except subprocess.TimeoutExpired:
                        failure = StageTimeout
                        context["release_error"] = "supervisor release exceeded kill grace"
                if child is not None and (
                    failure or release_failure or not retain_descendants or returncode != 0
                ):
                    saved = {}
                    if threading.current_thread() is threading.main_thread():
                        for sig in (signal.SIGINT, signal.SIGTERM):
                            saved[sig] = signal.signal(sig, signal.SIG_IGN)
                    try:
                        context["cleanup"] = _cleanup(child, owned, grace, kill, hold_leader=True)
                    except OSError as error:
                        context["cleanup"] = {"error": str(error), "surviving_processes": owned}
                    finally:
                        for sig, handler in saved.items():
                            signal.signal(sig, handler)
                context.update(
                    elapsed_seconds=time.monotonic() - started,
                    returncode=returncode,
                    supervisor_returncode=child.returncode if child else None,
                    status="cancelled"
                    if failure is StageCancelled
                    else "timeout"
                    if failure
                    else "failed"
                    if release_failure
                    else "completed",
                )
                write_evidence(evidence, context)
        stdout = stdout_path.read_text(errors="replace")
        stderr = stderr_path.read_text(errors="replace")
        with os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as output:
            output.write(json.dumps(context) + "\n" + stdout + stderr)
    if failure:
        raise failure(stage, context)
    if release_failure:
        raise release_failure
    assert child is not None
    return subprocess.CompletedProcess(
        command, returncode if returncode is not None else child.returncode, stdout, stderr
    )
