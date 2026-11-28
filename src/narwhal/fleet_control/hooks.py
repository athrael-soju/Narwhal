"""Run deployment-specific hook commands and capture their outcome."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Hook
from .records import owner_only

TAIL_BYTES = 4096
KILL_GRACE_S = 5.0
# The package that held the reference engine hook before it moved into the wheel.
MOVED_PACKAGE = "tools.fleet_control"
NEW_PACKAGE = "narwhal.fleet_control"
# The reference engine hook pauses and resumes; its stop and start are retired, because a
# container started again fails its attestation.
REFERENCE_HOOK = NEW_PACKAGE + ".engine_hook"
RETIRED_ACTIONS = ("stop", "start")
# Bound on each interpreter that `check_hooks` asks whether a hook's module imports, in seconds.
FIND_SPEC_TIMEOUT_S = 30.0
_PYTHON = re.compile(r"python[0-9.]*")
# Ask the hook's interpreter, from the hook's working directory, whether the module imports.
_FIND_SPEC = (
    "import importlib.util, sys\n"
    "try:\n"
    "    found = importlib.util.find_spec(sys.argv[1]) is not None\n"
    "except (ImportError, ValueError):\n"
    "    found = False\n"
    "sys.exit(0 if found else 1)\n"
)


@dataclass(frozen=True)
class HookResult:
    """Exit status, duration and the output log of one hook run."""

    hook: str
    argv: tuple[str, ...]
    exit_code: int | None
    timed_out: bool
    duration_s: float
    log: Path
    tail: str

    @property
    def ok(self) -> bool:
        """Return whether the command exited 0 within its timeout."""
        return self.exit_code == 0 and not self.timed_out

    def document(self, base: Path) -> dict[str, Any]:
        """Return the run-record entry, naming the log relative to the session directory."""
        return {
            "hook": self.hook,
            "argv": list(self.argv),
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration_s": round(self.duration_s, 3),
            "log": str(self.log.relative_to(base)),
            "tail": self.tail,
        }


def check_hooks(
    hooks: Mapping[str, Hook], env: Mapping[str, str], cwd: Path | None = None
) -> list[str]:
    """Return the problem with each hook whose command cannot start as configured.

    The executable must exist, as the hook resolves it from `cwd` and `env`'s PATH. A
    `python -m <module>` hook's module must import in the hook's interpreter, run from `cwd`. A
    hook that names a module of `tools.fleet_control` is refused with the module's new path.
    """
    cwd = Path.cwd() if cwd is None else cwd
    problems = []
    for name, hook in sorted(hooks.items()):
        problem = _hook_problem(hook, env, cwd)
        if problem:
            problems.append(f"hooks.{name}: {problem}")
    return problems


def _hook_problem(hook: Hook, env: Mapping[str, str], cwd: Path) -> str:
    executable = hook.argv[0]
    module = _module(hook.argv)
    if module is not None and (module == MOVED_PACKAGE or module.startswith(MOVED_PACKAGE + ".")):
        moved = NEW_PACKAGE + module.removeprefix(MOVED_PACKAGE)
        return f"module {module} moved to {moved}; run -m {moved}"
    if module == REFERENCE_HOOK:
        words = hook.argv[hook.argv.index(module) + 1 :] if module in hook.argv else ()
        if set(words[: words.index("--")] if "--" in words else words) & set(RETIRED_ACTIONS):
            return (
                f"{REFERENCE_HOOK} no longer stops or starts an engine: a container started "
                "again fails its attestation; bring a stopped engine back with narwhal deploy "
                "run, and remove this hook"
            )
    if os.sep in executable:
        path = cwd / executable
        if not (path.is_file() and os.access(path, os.X_OK)):
            return f"executable {executable} does not exist or is not executable"
        found = str(path)
    else:
        located = shutil.which(executable, path=env.get("PATH", os.defpath))
        if located is None:
            return f"executable {executable} is not on PATH"
        found = located
    if module is None:
        return ""
    try:
        result = subprocess.run(
            [found, "-c", _FIND_SPEC, module],
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=FIND_SPEC_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"could not ask {executable} whether module {module} imports: {exc}"
    if result.returncode != 0:
        return f"module {module} is not importable by {executable}"
    return ""


def _module(argv: tuple[str, ...]) -> str | None:
    """Return the module of a `python [options] -m <module>` command, or None."""
    if not _PYTHON.fullmatch(os.path.basename(argv[0])):
        return None
    words = iter(enumerate(argv[1:], start=1))
    for index, word in words:
        if word == "-m":
            return argv[index + 1] if index + 1 < len(argv) else None
        if word.startswith("-m") and len(word) > 2:
            return word[2:]
        if word in ("-X", "-W"):
            next(words, None)
        elif not word.startswith("-") or word == "-":
            return None
    return None


async def run_hook(hook: Hook, env: Mapping[str, str], log: Path) -> HookResult:
    """Run `hook` in its own process group, writing stdout and stderr to `log`.

    A command that outlives its timeout, or whose caller is cancelled, receives SIGTERM
    and then SIGKILL across its whole process group.
    """
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    started = time.monotonic()
    timed_out = False
    with open(log, "x", opener=owner_only) as output:
        process = await asyncio.create_subprocess_exec(
            *hook.argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
            env=dict(env),
            start_new_session=True,
        )
        try:
            await asyncio.wait_for(process.wait(), hook.timeout_s)
        except TimeoutError:
            timed_out = True
            await terminate(process)
        except asyncio.CancelledError:
            await asyncio.shield(terminate(process))
            raise
    return HookResult(
        hook.name,
        hook.argv,
        None if timed_out else process.returncode,
        timed_out,
        time.monotonic() - started,
        log,
        tail(log),
    )


async def terminate(process: asyncio.subprocess.Process) -> None:
    """Send SIGTERM, then SIGKILL after a grace period, to the process's whole group."""
    for sig, grace in ((signal.SIGTERM, KILL_GRACE_S), (signal.SIGKILL, None)):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, sig)
        try:
            await asyncio.wait_for(process.wait(), grace)
            return
        except TimeoutError:
            continue


def tail(path: Path) -> str:
    """Return the last TAIL_BYTES of a log file as text."""
    with open(path, "rb") as stream:
        stream.seek(max(0, path.stat().st_size - TAIL_BYTES))
        return stream.read().decode(errors="replace")
