"""Resolve management hosts and run time-limited SSH commands against pinned host keys."""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, TypeVar

ROLE = re.compile(r"router|standby-router|load-balancer|witness|engine-[1-9][0-9]*")
ROUTER_ROLES = ("router", "standby-router")
# NARWHAL_STAGE_<STAGE>_TIMEOUT_SECONDS and NARWHAL_STAGE_TIMEOUT_SECONDS override these seconds.
STAGE_LIMITS = {
    "access": 60.0,
    "model": 21600.0,
    "discover": 3600.0,
    "images": 1800.0,
    "roles": 600.0,
    "engine-inspect": 300.0,
    "engine-prepare": 300.0,
    "engine-check": 1800.0,
    "engine-start": 1800.0,
    "engine-probe": 300.0,
    "cache-capture": 600.0,
    "transfer-measure": 900.0,
    "fabric-budget": 300.0,
    "fabric-edge": 300.0,
    "fleet-inventory": 60.0,
    "attest-capture": 900.0,
    "sidecar-start": 300.0,
    "sidecar-verify": 300.0,
    "finalize-fleet": 300.0,
    "profile": 7200.0,
    "calibrate": 7200.0,
    "fleet-limits": 300.0,
    "preflight": 3600.0,
    "witness-start": 300.0,
    "router-start": 600.0,
    "load-balancer": 300.0,
    "monitoring": 600.0,
    "trial": 3600.0,
    "down": 300.0,
    "deployment-status": 60.0,
}
# `timeout` reads a zero duration as no limit, and `bounded` passes milliseconds.
MIN_STAGE_LIMIT_S = 0.001
CONNECT_TIMEOUT_S = 30
KILL_AFTER_S = 5
HOST_GRACE_S = 30.0
STOP_LIMIT_S = 30.0
INTERRUPT_POLL_S = 0.1
TUNNEL_STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP)
TUNNEL_STOP_S = 5.0
COMMANDS_DIRECTORY = ".cache/narwhal-commands"
# Exit statuses of coreutils `timeout` when it stopped the command with SIGTERM or SIGKILL.
TIMEOUT_STATUSES = (124, 137)
HOST_CAUSE = "narwhal-host: "
# SendEnv in ssh_config adds to the command line's, so the client environment holds only these.
CLIENT_KEYS = frozenset({"PATH", "HOME", "TERM", "SSH_AUTH_SOCK", "XDG_RUNTIME_DIR"})
HOST_KEY_FAILURES = ("Host key verification failed", "REMOTE HOST IDENTIFICATION HAS CHANGED")
START_REPORT = "narwhal-started-"
# OpenSSH exits with this status when the connection failed, and otherwise with the command's.
SSH_FAILED = 255
# OpenSSH's default MaxStartups, 10:30:100, drops new connections past 10 unauthenticated.
SSH_STARTUPS = 10
# Leaves room for the connection that stops an interrupted command and for another client.
STARTUPS = SSH_STARTUPS - 2
# No retry starts later than CONNECT_TIMEOUT_S after the first attempt.
CONNECT_RETRY_S = (1.0, 2.0, 4.0, 8.0)
REFUSALS = (*HOST_KEY_FAILURES, "Permission denied")


@dataclass(frozen=True)
class Host:
    id: str
    ssh_env: str
    password_env: str | None
    roles: tuple[str, ...]


def destination(value: str, name: str) -> str:
    """Return an SSH destination after checking that OpenSSH cannot read it as options."""
    if not value or value.startswith("-") or any(c.isspace() for c in value):
        raise ValueError(f"{name} must be an SSH alias or user@host")
    return value


def load_hosts(path: Path, env: Mapping[str, str]) -> list[Host]:
    """Resolve each role to one host and reject duplicate destination entries."""
    hosts: list[Host] = []
    ids: set[str] = set()
    destinations: set[str] = set()
    roles: set[str] = set()
    for entry in json.loads(path.read_text())["hosts"]:
        host = Host(entry["id"], entry["ssh_env"], entry.get("password_env"), tuple(entry["roles"]))
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", host.id) or host.id in ids:
            raise ValueError("Inventory host IDs must be unique lowercase names")
        if not host.roles:
            raise ValueError(f"{host.id}: assign at least one role")
        for name in (host.ssh_env, host.password_env):
            if name is not None and not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
                raise ValueError(f"{host.id}: use environment variable names for access")
            if name is not None and not env.get(name):
                raise ValueError(f"{host.id}: {name} is unset or empty")
        target = destination(env[host.ssh_env], f"{host.id}: {host.ssh_env}")
        if target in destinations:
            raise ValueError(f"{host.id}: combine roles that use the same management destination")
        for role in host.roles:
            if not ROLE.fullmatch(role) or role in roles:
                raise ValueError(
                    f"{host.id}: each router, load balancer or numbered engine role needs one owner"
                )
            roles.add(role)
        hosts.append(host)
        ids.add(host.id)
        destinations.add(target)
    if "router" not in roles or not any(role.startswith("engine-") for role in roles):
        raise ValueError("Inventory needs a router and at least one engine role")
    return hosts


def write_private(path: Path, data: bytes) -> None:
    """Write `data` to a new file at `path` that only its owner can read.

    An existing file or symbolic link at `path` is refused.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def replace_private(path: Path, data: bytes) -> None:
    """Write `data` to `path` as `write_private` does, replacing any file already there.

    A symbolic link at `path` is replaced, never followed.
    """
    pending = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}")
    write_private(pending, data)
    try:
        os.replace(pending, path)
    except BaseException:
        pending.unlink(missing_ok=True)
        raise


def stage_limit(env: Mapping[str, str], stage: str) -> float:
    """Return the seconds one remote command of `stage` may run."""
    default = STAGE_LIMITS[stage]
    for name in (
        "NARWHAL_STAGE_" + re.sub(r"[^A-Z0-9]", "_", stage.upper()) + "_TIMEOUT_SECONDS",
        "NARWHAL_STAGE_TIMEOUT_SECONDS",
    ):
        if name in env:
            try:
                value = float(env[name])
            except ValueError:
                value = math.nan
            if not math.isfinite(value) or value < MIN_STAGE_LIMIT_S:
                raise ValueError(f"{name} must be finite and at least {MIN_STAGE_LIMIT_S:g}")
            return value
    return default


def trust_options(store: Path) -> list[str]:
    """Return the OpenSSH options that hold a connection to the host keys in `store`."""
    values = {
        "StrictHostKeyChecking": "yes",
        "UpdateHostKeys": "no",
        "GlobalKnownHostsFile": "/dev/null",
        "UserKnownHostsFile": str(store),
        "KnownHostsCommand": "none",
        "VerifyHostKeyDNS": "no",
        "ControlMaster": "no",
        "ControlPath": "none",
        "ControlPersist": "no",
        "ProxyJump": "none",
        "ProxyCommand": "none",
        "PermitLocalCommand": "no",
        "RemoteCommand": "none",
        "ForwardAgent": "no",
        "ForwardX11": "no",
        # OpenSSH keeps the first SetEnv it reads, so this value displaces any that ssh_config sets.
        "SetEnv": "NARWHAL_DEPLOY=1",
        "ConnectTimeout": str(CONNECT_TIMEOUT_S),
    }
    return [argument for name, value in values.items() for argument in ("-o", f"{name}={value}")]


# No leading zero: dash reads `kill -- -01` as `kill -- -1`, a signal to every process of the user.
PID_PATTERN = '"" | *[!0-9]* | 0* | 1'


def _marker(token: str) -> str:
    return f'"$HOME"/{COMMANDS_DIRECTORY}/{token}'


def bounded(script: str, limit: float, token: str) -> str:
    """Return a host command that runs `script` under coreutils `timeout` at `limit`.

    The record directory must belong to the SSH user and be writable by no one else.
    """
    marker = _marker(token)
    directory = f'"$HOME"/{COMMANDS_DIRECTORY}'
    shown = f"$HOME/{COMMANDS_DIRECTORY}"
    pending = f'"$HOME"/{COMMANDS_DIRECTORY}/.{token}.$$'
    refuse = f'{{ echo "{HOST_CAUSE}$1" >&2; exit 125; }}'
    start = (
        f"fail() {refuse}\n"
        f'case "$PPID" in {PID_PATTERN}) fail "timeout has no usable process ID" ;; esac\n'
        f'tr "\\000" " " < /proc/"$PPID"/cmdline 2> /dev/null | grep -q -- narwhal-{token} ||\n'
        '  fail "the parent of the command is not its timeout"\n'
        'group=$(sed "s/^.*) //" /proc/$$/stat | cut -d" " -f3)\n'
        'test "$group" = "$PPID" || fail "timeout did not give the command a process group"\n'
        f"(set -C && umask 077 && printf '%s\\n' \"$PPID\" > {pending}) 2> /dev/null &&\n"
        f"  mv -f {pending} {marker} ||\n"
        f'  {{ rm -f {pending}; fail "cannot record the command in {shown}; make it writable"; }}\n'
        f'exec sh -c "$1" narwhal-{token}'
    )
    return (
        f"echo {START_REPORT}{token}\n"
        "command -v timeout > /dev/null 2>&1 || "
        f"{{ echo '{HOST_CAUSE}the host lacks the coreutils timeout command' >&2; exit 127; }}\n"
        f"(umask 077 && mkdir -p {directory}) 2> /dev/null\n"
        f'test -d {directory} && test -w {directory} || {{ echo "{HOST_CAUSE}cannot create '
        f'{shown} to record the command; make it writable" >&2; exit 125; }}\n'
        f"! test -L {directory} && test -O {directory} || "
        f'{{ echo "{HOST_CAUSE}{shown} is a symbolic link or belongs to another user" >&2; '
        "exit 125; }\n"
        f'case "$(stat -c %a {directory})" in *[2367][0-7] | *[2367])\n'
        f'  echo "{HOST_CAUSE}{shown} is writable by other users; run chmod go-w on it" >&2\n'
        "  exit 125 ;;\n"
        "esac\n"
        f"timeout -k {KILL_AFTER_S} {limit:.3f}s sh -c {shlex.quote(start)} narwhal-{token} "
        f"{shlex.quote(script)}\n"
        "status=$?\n"
        'case "$status" in\n'
        "  124 | 137)\n"
        f"    pid=$(cat {marker} 2> /dev/null)\n"
        "    # Only a process ID that the command's own timeout recorded names its group.\n"
        '    case "$pid" in\n'
        f"      {PID_PATTERN}) ;;\n"
        '      *) kill -s KILL -- "-$pid" 2> /dev/null ;;\n'
        "    esac\n"
        "    ;;\n"
        "esac\n"
        f"rm -f {marker}\n"
        'exit "$status"'
    )


def stop_script(token: str) -> str:
    """Return a host command that stops the command `bounded` started under `token`."""
    marker = _marker(token)
    return (
        f"test -f {marker} || {{ echo 'no command is running'; exit 0; }}\n"
        f"pid=$(cat {marker})\n"
        f"rm -f {marker}\n"
        f'case "$pid" in {PID_PATTERN}) exit 0 ;; esac\n'
        f'tr "\\000" " " < /proc/"$pid"/cmdline 2> /dev/null | grep -q -- narwhal-{token} ||\n'
        "  { echo 'already ended'; exit 0; }\n"
        'kill -s TERM -- "-$pid" 2> /dev/null\n'
        "tries=0\n"
        f'while kill -s 0 -- "-$pid" 2> /dev/null && test "$tries" -lt {KILL_AFTER_S * 10}; do\n'
        "  sleep 0.1; tries=$((tries + 1))\n"
        "done\n"
        'kill -s KILL -- "-$pid" 2> /dev/null\n'
        'echo "stopped $pid"'
    )


class RemoteError(RuntimeError):
    """A remote command failed on the named host."""

    def __init__(self, host: str, stage: str, operation: str, log: Path, cause: str = ""):
        self.stage = stage
        self.context = {"host": host, "operation": operation, "log": str(log)}
        super().__init__(f"{host}: blocked at {operation}{cause}; inspect {log}")


class RemoteTimeout(TimeoutError):
    """A remote command exceeded its stage's time limit on the named host."""

    def __init__(self, host: str, stage: str, operation: str, log: Path, limit: float):
        self.stage = stage
        self.context = {
            "host": host,
            "operation": operation,
            "log": str(log),
            "budget_seconds": limit,
        }
        super().__init__(
            f"{host}: {operation} exceeded the {limit:g}s {stage} time limit; inspect {log}"
        )


class SignalStop(KeyboardInterrupt):
    """SIGTERM or SIGHUP stopped an interactive command, as Ctrl+C would."""

    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"signal {signum}")


@contextmanager
def _signal_stops() -> Iterator[None]:
    """Raise SignalStop for SIGTERM and SIGHUP while the block runs in the main thread."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(signum: int, frame: object) -> None:
        raise SignalStop(signum)

    previous = {sig: signal.signal(sig, stop) for sig in TUNNEL_STOP_SIGNALS}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    """Kill the process group of a local `ssh`, which may already have exited."""
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)


class CommandCancelled(KeyboardInterrupt):
    """Another thread interrupted this thread's host command through its `Interruption`."""


class Interruption:
    """A handle that lets another thread interrupt the host commands one thread runs.

    A thread runs its commands under `interruptible(interruption)`.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending = False
        self._running: set[str] = set()
        self._hit: set[str] = set()

    def interrupt(self) -> None:
        with self._lock:
            if not self._running:
                self._pending = True
            self._hit |= self._running

    def _take(self) -> bool:
        """Whether an interruption waits for the next command, which takes it."""
        with self._lock:
            pending, self._pending = self._pending, False
            return pending

    def _enter(self, token: str) -> None:
        with self._lock:
            self._running.add(token)
            if self._pending:
                self._pending = False
                self._hit.add(token)

    def _interrupted(self, token: str) -> bool:
        """Return whether an interruption reached the command `token` names."""
        with self._lock:
            if token in self._hit:
                self._hit.discard(token)
                return True
            return False

    def _leave(self, token: str) -> None:
        with self._lock:
            self._running.discard(token)
            if token in self._hit:
                self._hit.discard(token)
                self._pending = True


class _Output:
    """Reads a host command's output as it arrives, and notes the report of its start.

    `started` is set once standard output holds the start report of `token`, which `stdout` omits.
    """

    def __init__(
        self, process: subprocess.Popen[bytes], token: str, on_start: Callable[[], None]
    ) -> None:
        self.started = threading.Event()
        self._report = f"{START_REPORT}{token}\n".encode()
        self._on_start = on_start
        self._stdout = bytearray()
        self._stderr = bytearray()
        self._threads = [
            threading.Thread(target=self._read, args=(process.stdout, self._stdout, True)),
            threading.Thread(target=self._read, args=(process.stderr, self._stderr, False)),
        ]
        for thread in self._threads:
            thread.daemon = True
            thread.start()

    def _read(self, stream: Any, into: bytearray, reports: bool) -> None:
        if stream is None:
            return
        searched = 0
        with suppress(OSError, ValueError), stream:
            while chunk := stream.read1(65536):
                into += chunk
                if reports and not self.started.is_set():
                    at = into.find(self._report, searched)
                    if at < 0:
                        searched = max(0, len(into) - len(self._report) + 1)
                        continue
                    del into[at : at + len(self._report)]
                    self.started.set()
                    self._on_start()

    def join(self, timeout: float | None = None) -> bool:
        """Wait for both streams to end, and return whether they did within `timeout`."""
        deadline = None if timeout is None else time.monotonic() + timeout
        for thread in self._threads:
            thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
        return not any(thread.is_alive() for thread in self._threads)

    @property
    def stdout(self) -> bytes:
        return bytes(self._stdout)

    @property
    def stderr(self) -> bytes:
        return bytes(self._stderr)


def _await(
    process: subprocess.Popen[bytes],
    output: _Output,
    timeout: float,
    interruption: Interruption | None,
    token: str,
    reached: str,
) -> None:
    """Wait up to `timeout` for the output of `process` to end and for it to exit.

    It raises `subprocess.TimeoutExpired` at the timeout.
    """
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        step = left if interruption is None else min(INTERRUPT_POLL_S, left)
        if output.join(step):
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=step)
                return
        if interruption is not None and interruption._interrupted(token):
            raise CommandCancelled(reached)


_THREAD = threading.local()


def current_interruption() -> Interruption | None:
    """Return the `Interruption` this thread's host commands run under, if any."""
    found: Interruption | None = getattr(_THREAD, "interruption", None)
    return found


@contextmanager
def interruptible(interruption: Interruption | None) -> Iterator[None]:
    """Run this thread's host commands under `interruption` until the block ends."""
    previous = current_interruption()
    _THREAD.interruption = interruption
    try:
        yield
    finally:
        _THREAD.interruption = previous


def _end(process: subprocess.Popen[bytes]) -> None:
    """Stop `process` with SIGTERM, and with SIGKILL if it outlives TUNNEL_STOP_S."""
    try:
        if process.poll() is None:
            process.terminate()
            process.wait(TUNNEL_STOP_S)
    except subprocess.TimeoutExpired:
        pass
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


@contextmanager
def _input(
    payload: Path | None, feed: Callable[[IO[bytes]], None] | None
) -> Iterator[tuple[IO[bytes], IO[bytes] | None]]:
    """Return the standard input of a host command, and the pipe end `feed` writes, if any."""
    if feed is None:
        with payload.open("rb") if payload else open(os.devnull, "rb") as stream:
            yield stream, None
        return
    read, write = os.pipe()
    with os.fdopen(read, "rb") as stream, os.fdopen(write, "wb") as sink:
        yield stream, sink


def _feed(
    feed: Callable[[IO[bytes]], None],
    sink: IO[bytes],
    errors: list[BaseException],
    settled: threading.Event,
    started: threading.Event,
) -> None:
    """Write the command's input once it started, so a connection that ran nothing read none."""
    settled.wait()
    if not started.is_set():
        with suppress(OSError):
            sink.close()
        return
    try:
        feed(sink)
        sink.close()
    except BaseException as error:
        errors.append(error)
        with suppress(OSError):
            sink.close()


class _Startups:
    """Counts the connections of this process that sshd may still hold unauthenticated."""

    def __init__(self, slots: int) -> None:
        self.slots = slots
        self._free = slots
        self._changed = threading.Condition()

    def acquire(self, count: int, timeout: float | None) -> bool:
        """Take `count` slots, and return False when they did not free within `timeout`."""
        with self._changed:
            if not self._changed.wait_for(lambda: self._free >= count, timeout):
                return False
            self._free -= count
            return True

    def release(self, count: int) -> None:
        with self._changed:
            self._free += count
            self._changed.notify_all()


_startups: _Startups | None = _Startups(STARTUPS)


def limit_startups(slots: int | None) -> None:
    """Let at most `slots` connections be unauthenticated at once; None lifts the limit."""
    global _startups
    _startups = None if slots is None else _Startups(slots)


class _Startup:
    """The slots one connection holds until its command starts. `release` may run twice."""

    def __init__(self, limit: _Startups | None, count: int) -> None:
        self._limit = limit
        self._count = 0 if limit is None else min(count, limit.slots)
        self._lock = threading.Lock()
        self._held = False

    def acquire(self, interruption: Interruption | None, token: str, message: str) -> None:
        """Wait for the slots.

        An interruption of the command `token` names raises `CommandCancelled` with `message`.
        """
        if self._limit is None:
            return
        poll = None if interruption is None else INTERRUPT_POLL_S
        while not self._limit.acquire(self._count, poll):
            if interruption is not None and interruption._interrupted(token):
                raise CommandCancelled(message)
        with self._lock:
            self._held = True
        if interruption is not None and interruption._interrupted(token):
            self.release()
            raise CommandCancelled(message)

    def release(self) -> None:
        with self._lock:
            held, self._held = self._held, False
        if held and self._limit is not None:
            self._limit.release(self._count)


@dataclass
class _Attempt:
    """What one connection of a host command came to."""

    returncode: int
    stdout: bytes
    stderr: bytes
    started: bool
    unanswered: bool
    began: float
    fed: list[BaseException]


# Hears each host command as it starts, by host ID and log heading; None while nothing watches.
_watcher: Callable[[str, str], None] | None = None


def watch(watcher: Callable[[str, str], None] | None) -> None:
    """Have `watcher` hear each host command as it starts; None stops it."""
    global _watcher
    _watcher = watcher


class SSH:
    """OpenSSH access that accepts only host keys from the supplied known-hosts file."""

    def __init__(self, env: Mapping[str, str], logs: Path):
        self.env = env
        self.client_env = {name: value for name, value in os.environ.items() if name in CLIENT_KEYS}
        store = env.get("NARWHAL_SSH_KNOWN_HOSTS", "")
        if not store or not Path(store).is_file():
            raise ValueError("NARWHAL_SSH_KNOWN_HOSTS must name the supplied known-hosts file")
        trusted = Path(store).resolve()
        # OpenSSH splits these option values at whitespace and expands % tokens in them.
        if any(c.isspace() or c == "%" for c in str(trusted)):
            raise ValueError(
                f"NARWHAL_SSH_KNOWN_HOSTS path {trusted} contains whitespace or %; "
                "move the file to a path without them"
            )
        self.logs = logs
        self.logs.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._running: dict[str, tuple[Host, str, str, subprocess.Popen]] = {}
        self._pausing: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self.options = trust_options(trusted)
        # Two through a jump host: the hop's connection and the host's reach one sshd.
        self._startups = 2 if env.get("NARWHAL_SSH_JUMP") else 1
        if jump := env.get("NARWHAL_SSH_JUMP"):
            # Key authentication only: the jump host has no password input.
            hop = [
                "ssh",
                *self.options,
                "-o",
                "BatchMode=yes",
                "-W",
                "[%h]:%p",
                destination(jump, "NARWHAL_SSH_JUMP"),
            ]
            self.options[self.options.index("ProxyCommand=none")] = "ProxyCommand=" + shlex.join(
                hop
            )

    def log(self, host: Host) -> Path:
        return self.logs / f"{host.id}.log"

    def _arguments(self, host: Host, options: list[str], *, prompts: bool = False) -> list[str]:
        args = ["ssh", *self.options, *options]
        if host.password_env:
            args += [
                "-o",
                "PreferredAuthentications=password",
                "-o",
                "PubkeyAuthentication=no",
                "-o",
                "NumberOfPasswordPrompts=1",
            ]
        elif not prompts:
            args += ["-o", "BatchMode=yes"]
        return [*args, self.env[host.ssh_env]]

    @contextmanager
    def _client(self, host: Host) -> Iterator[dict[str, str]]:
        """Yield the client environment, with a private askpass helper for a password host."""
        if not host.password_env:
            yield dict(self.client_env)
            return
        with tempfile.TemporaryDirectory(dir=self.logs, prefix=".askpass-") as folder:
            channel = Path(folder) / "password"
            os.mkfifo(channel, 0o600)
            # Opening read-write never blocks, and keeps the contents until the helper reads them.
            pipe = os.open(channel, os.O_RDWR)
            try:
                os.write(pipe, self.env[host.password_env].encode() + b"\n")
                helper = Path(folder) / "askpass"
                write_private(
                    helper, f"#!/bin/sh\nexec head -n 1 {shlex.quote(str(channel))}\n".encode()
                )
                helper.chmod(0o700)
                yield {
                    **self.client_env,
                    "SSH_ASKPASS": str(helper),
                    "SSH_ASKPASS_REQUIRE": "force",
                }
            finally:
                os.close(pipe)

    def _record(self, host: Host, heading: str) -> IO[str]:
        if (watcher := _watcher) is not None:
            watcher(host.id, heading)
        fd = os.open(self.log(host), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        log = os.fdopen(fd, "w")
        log.write(f"\n[{heading}]\n")
        log.flush()
        return log

    def run(
        self,
        host: Host,
        stage: str,
        operation: str,
        script: str,
        *,
        payload: Path | None = None,
        reason: str | None = None,
        feed: Callable[[IO[bytes]], None] | None = None,
    ) -> str:
        """Run `script` on `host` within its stage's time limit and return its output.

        A failure quotes the last error line that starts with `HOST_CAUSE` or with `reason`.
        """
        limit = stage_limit(self.env, stage)
        log_path = self.log(host)
        token = uuid.uuid4().hex
        interruption = current_interruption()
        before = f"{host.id}: {operation} was interrupted before it started"
        if interruption is not None and interruption._take():
            raise CommandCancelled(before)
        command = "sh -c " + shlex.quote(bounded(script, limit, token))
        if interruption is not None:
            interruption._enter(token)
        try:
            with self._record(host, f"{stage}: {operation}") as log:
                log.write(script + "\n")
                log.flush()
                first = time.monotonic()
                failed = 0
                while True:
                    attempt = self._attempt(
                        host, stage, operation, command, token, limit, payload, feed, before
                    )
                    expired = attempt.unanswered or (
                        attempt.returncode in TIMEOUT_STATUSES
                        and time.monotonic() - attempt.began >= limit
                    )
                    if attempt.unanswered:
                        log.write(f"timeout={limit:g}s; the host did not answer\n")
                    elif expired:
                        log.write(f"timeout={limit:g}s; the host stopped the command\n")
                    else:
                        log.write(f"exit={attempt.returncode}\n")
                    for output in (attempt.stdout, attempt.stderr):
                        if output:
                            log.write(output.decode(errors="replace"))
                    lines = attempt.stderr.decode(errors="replace").splitlines()
                    unstarted = (
                        attempt.returncode == SSH_FAILED
                        and not attempt.started
                        and not attempt.unanswered
                    )
                    if not unstarted or any(
                        refusal in line for line in lines for refusal in REFUSALS
                    ):
                        break
                    failed += 1
                    if failed > len(CONNECT_RETRY_S):
                        break
                    delay = CONNECT_RETRY_S[failed - 1]
                    if time.monotonic() - first + delay > CONNECT_TIMEOUT_S:
                        break
                    log.write(
                        "\nthe connection failed before the command started; "
                        f"retry {failed} of {len(CONNECT_RETRY_S)} in {delay:g}s\n"
                    )
                    log.flush()
                    if not self._pause(token, delay, interruption, before):
                        break
        finally:
            if interruption is not None:
                interruption._leave(token)
        if expired:
            raise RemoteTimeout(host.id, stage, operation, log_path, limit)
        if attempt.returncode:
            causes = [
                line[len(prefix) :]
                for line in lines
                for prefix in (HOST_CAUSE, reason)
                if prefix and line.startswith(prefix)
            ]
            if any(failure in line for line in lines for failure in HOST_KEY_FAILURES):
                causes.append(
                    "the host key differs from the spec.ssh.knownHosts file or is missing from it"
                )
            if failed and not causes:
                times = f", on each of {failed} attempts" if failed > 1 else ""
                last = f": {lines[-1].strip()}" if lines and lines[-1].strip() else ""
                causes.append(f"the SSH connection failed before the command started{times}{last}")
            cause = f": {causes[-1]}" if causes else ""
            raise RemoteError(host.id, stage, operation, log_path, cause)
        # The script may stop reading early, so a BrokenPipeError of `feed` is no failure.
        failures = [error for error in attempt.fed if not isinstance(error, BrokenPipeError)]
        if failures:
            raise RemoteError(host.id, stage, operation, log_path, f": {failures[0]}")
        return attempt.stdout.decode(errors="replace").strip()

    def _attempt(
        self,
        host: Host,
        stage: str,
        operation: str,
        command: str,
        token: str,
        limit: float,
        payload: Path | None,
        feed: Callable[[IO[bytes]], None] | None,
        before: str,
    ) -> _Attempt:
        """Open one connection to `host` for `command` and wait for it to end."""
        interruption = current_interruption()
        startup = _Startup(_startups, self._startups)
        settled = threading.Event()

        def started() -> None:
            startup.release()
            settled.set()

        with self._client(host) as client, _input(payload, feed) as (stream, sink):
            args = [*self._arguments(host, ["-T", "-o", "ClearAllForwardings=yes"]), command]
            fed: list[BaseException] = []
            writer: threading.Thread | None = None
            startup.acquire(interruption, token, before)
            try:
                began = time.monotonic()
                process = subprocess.Popen(
                    args,
                    stdin=stream,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=client,
                    start_new_session=True,
                )
                stream.close()
                output = _Output(process, token, started)
                if feed is not None and sink is not None:
                    writer = threading.Thread(
                        target=_feed, args=(feed, sink, fed, settled, output.started), daemon=True
                    )
                    writer.start()
                with self._lock:
                    self._running[token] = (host, stage, operation, process)
                unanswered = False
                # sshd signals no command without a terminal, so a second connection stops it first.
                try:
                    _await(
                        process,
                        output,
                        limit + HOST_GRACE_S,
                        interruption,
                        token,
                        f"{host.id}: {operation} was interrupted",
                    )
                except subprocess.TimeoutExpired:
                    unanswered = True
                    _kill_group(process)
                    self.stop(host, stage, operation, token)
                    process.wait()
                    output.join()
                except BaseException:
                    _kill_group(process)
                    self.stop(host, stage, operation, token)
                    process.wait()
                    output.join()
                    raise
                finally:
                    with self._lock:
                        self._running.pop(token, None)
            finally:
                startup.release()
                settled.set()
                if writer is not None:
                    writer.join()
        return _Attempt(
            process.returncode,
            output.stdout,
            output.stderr,
            output.started.is_set(),
            unanswered,
            began,
            fed,
        )

    def _pause(
        self, token: str, delay: float, interruption: Interruption | None, before: str
    ) -> bool:
        """Wait `delay` seconds before a retry, and return False when `cancel` ended the wait.

        An interruption of the command `token` names raises `CommandCancelled` with `before`.
        """
        cancelled = threading.Event()
        with self._lock:
            self._pausing[token] = cancelled
        try:
            deadline = time.monotonic() + delay
            while (left := deadline - time.monotonic()) > 0:
                if cancelled.wait(left if interruption is None else min(INTERRUPT_POLL_S, left)):
                    return False
                if interruption is not None and interruption._interrupted(token):
                    raise CommandCancelled(before)
            return True
        finally:
            with self._lock:
                self._pausing.pop(token, None)

    def stop(self, host: Host, stage: str, operation: str, token: str) -> None:
        """Stop the host command started under `token`, within `STOP_LIMIT_S`.

        A failure to reach the host is logged, not raised.
        """
        with self._record(host, f"{stage}: stop {operation}") as log:
            try:
                with self._client(host) as client:
                    args = [
                        *self._arguments(host, ["-T", "-o", "ClearAllForwardings=yes"]),
                        "sh -c " + shlex.quote(stop_script(token)),
                    ]
                    process = subprocess.Popen(
                        args,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        env=client,
                        start_new_session=True,
                    )
                    try:
                        output, _ = process.communicate(timeout=STOP_LIMIT_S)
                    finally:
                        with suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                log.write(f"exit={process.returncode}\n" + output.decode(errors="replace"))
            except (OSError, subprocess.SubprocessError) as error:
                log.write(f"the command may still run until its time limit: {error}\n")

    def cancel(self) -> None:
        """Stop every host command in flight, locally and on its host, and end every wait to retry.

        Call this from the thread that received an interruption.
        """
        with self._lock:
            running = dict(self._running)
            for pausing in self._pausing.values():
                pausing.set()
        for _, _, _, process in running.values():
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        stops = [
            threading.Thread(target=self.stop, args=(host, stage, operation, token))
            for token, (host, stage, operation, _) in running.items()
        ]
        for stop in stops:
            stop.start()
        for stop in stops:
            stop.join()

    def shell(self, host: Host, script: str) -> None:
        """Run an interactive `script` on `host` in this terminal, with no time limit."""
        with self._record(host, "role shell") as log, self._client(host) as client:
            log.write(script + "\n")
            log.flush()
            args = [*self._arguments(host, ["-t"], prompts=True), "sh -c " + shlex.quote(script)]
            result = subprocess.run(args, env=client)
            log.write(f"exit={result.returncode}\n")
        if result.returncode:
            raise RemoteError(host.id, "shell", "role shell", self.log(host))

    def tunnel(self, host: Host, forwards: list[str]) -> None:
        """Hold local port forwards to `host` until SSH exits or the operator interrupts."""
        options = [
            "-N",
            "-T",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
        ]
        for forward in forwards:
            options += ["-L", forward]
        with (
            _signal_stops(),
            self._record(host, "service tunnel") as log,
            self._client(host) as client,
        ):
            log.write(" ".join(forwards) + "\n")
            log.flush()
            process = subprocess.Popen(
                self._arguments(host, options), stdin=subprocess.DEVNULL, env=client
            )
            try:
                returncode = process.wait()
            except BaseException:
                _end(process)
                log.write(f"stopped; ssh exit={process.returncode}\n")
                raise
            log.write(f"exit={returncode}\n")
        if returncode:
            raise RemoteError(host.id, "tunnel", "service tunnel", self.log(host))

    @contextmanager
    def forward(
        self, host: Host, stage: str, forwards: Mapping[str, tuple[str, int]]
    ) -> Iterator[Forwards]:
        """Hold workstation Unix sockets forwarded to `host` while the block runs.

        It raises RemoteError if SSH fails first or no socket accepts a connection in time.
        """
        directory = Path(tempfile.mkdtemp(prefix="narwhal-forward-"))
        sockets = {name: directory / f"{name}.sock" for name in forwards}
        options = [
            "-N",
            "-T",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "StreamLocalBindMask=0177",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
        ]
        specs = []
        for name, (address, port) in forwards.items():
            target = f"[{address}]" if ":" in address else address
            specs.append(f"{sockets[name]}:{target}:{port}")
            options += ["-L", specs[-1]]
        operation = "forward " + ", ".join(specs)
        try:
            with self._record(host, f"forwards of {stage}") as log, self._client(host) as client:
                log.write(" ".join(specs) + "\n")
                log.flush()
                process = subprocess.Popen(
                    self._arguments(host, options),
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    env=client,
                )
                held = Forwards(sockets, process, host.id, stage, operation, self.log(host))
                try:
                    pending = set(sockets.values())
                    deadline = time.monotonic() + CONNECT_TIMEOUT_S
                    while pending:
                        held.check()
                        for path in sorted(pending):
                            with (
                                suppress(OSError),
                                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe,
                            ):
                                probe.settimeout(0.5)
                                probe.connect(str(path))
                                pending.discard(path)
                        if pending and time.monotonic() >= deadline:
                            raise RemoteError(
                                host.id,
                                stage,
                                operation,
                                self.log(host),
                                f": no forward listened within {CONNECT_TIMEOUT_S}s",
                            )
                        if pending:
                            time.sleep(0.1)
                    held.check()
                    yield held
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=KILL_AFTER_S)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                    log.write(f"exit={process.returncode}\n")
        finally:
            shutil.rmtree(directory, ignore_errors=True)


@dataclass(frozen=True)
class Forwards:
    """The Unix sockets of one held `SSH.forward`, by name, and the `ssh` process behind them."""

    sockets: Mapping[str, Path]
    process: subprocess.Popen[bytes]
    host: str
    stage: str
    operation: str
    log: Path

    def check(self) -> None:
        """Raise RemoteError once the forwards' `ssh` has exited."""
        if self.process.poll() is not None:
            raise RemoteError(
                self.host,
                self.stage,
                self.operation,
                self.log,
                f": ssh exited {self.process.returncode}",
            )


Item = TypeVar("Item")
Result = TypeVar("Result")


def parallel(
    ssh: object, function: Callable[[Item], Result], items: Iterable[Item], workers: int
) -> Iterator[tuple[Item, Result]]:
    """Run `function` over `items` in up to `workers` threads, yielding results in order.

    On an interrupt or a failed call, the host commands in flight stop through `ssh.cancel`.
    """
    jobs = list(items)
    pool = ThreadPoolExecutor(max_workers=max(1, min(workers, len(jobs))))
    interruption = current_interruption()

    def call(job: Item) -> Result:
        with interruptible(interruption):
            return function(job)

    futures = [pool.submit(call, job) for job in jobs]
    try:
        for job, future in zip(jobs, futures, strict=True):
            yield job, future.result()
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        cancel = getattr(ssh, "cancel", None)
        while not all(future.done() for future in futures):
            if cancel is not None:
                cancel()
            wait(futures, timeout=0.1)
        raise
    finally:
        pool.shutdown()
