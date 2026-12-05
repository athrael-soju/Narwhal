"""SSH host inventory and bounded remote commands over SSH."""

from __future__ import annotations

import json
import os
import re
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

from narwhal.files import write_private

from ..pipeline.commands import (
    CommandCancelled,
    Interruption,
    RemoteError,
    RemoteTimeout,
    current_interruption,
    interruptible,
    stage_limit,
)

ROLE = re.compile(r"router|standby-router|load-balancer|witness|engine-[1-9][0-9]*")
ROUTER_ROLES = ("router", "standby-router")
CONNECT_TIMEOUT_S = 30
KILL_AFTER_S = 5
HOST_GRACE_S = 30.0
STOP_LIMIT_S = 30.0
INTERRUPT_POLL_S = 0.1
TUNNEL_STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP)
TUNNEL_STOP_S = 5.0
COMMANDS_DIRECTORY = ".cache/narwhal-commands"
# coreutils timeout exits 124 when the limit expires and 137 after its KILL.
TIMEOUT_STATUSES = (124, 137)
HOST_CAUSE = "narwhal-host: "
CLIENT_KEYS = frozenset({"PATH", "HOME", "TERM", "SSH_AUTH_SOCK", "XDG_RUNTIME_DIR"})
HOST_KEY_FAILURES = ("Host key verification failed", "REMOTE HOST IDENTIFICATION HAS CHANGED")
START_REPORT = "narwhal-started-"
# ssh exits 255 on an error of its own.
SSH_FAILED = 255
# sshd starts to drop unauthenticated connections at 10 of them, the default MaxStartups.
SSH_STARTUPS = 10
STARTUPS = SSH_STARTUPS - 2
CONNECT_RETRY_S = (1.0, 2.0, 4.0, 8.0)
REFUSALS = (*HOST_KEY_FAILURES, "Permission denied")


@dataclass(frozen=True)
class Host:
    """Host of the inventory with its access variables and roles."""

    id: str
    ssh_env: str
    password_env: str | None
    roles: tuple[str, ...]


def destination(value: str, name: str) -> str:
    """Validated SSH destination, an alias or user@host."""
    if not value or value.startswith("-") or any(c.isspace() for c in value):
        raise ValueError(f"{name} must be an SSH alias or user@host")
    return value


def load_hosts(path: Path, env: Mapping[str, str]) -> list[Host]:
    """Hosts of an inventory file, checked for unique IDs, destinations and roles."""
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


def trust_options(store: Path) -> list[str]:
    """SSH options that accept only the keys in the given known-hosts file."""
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
        "ConnectTimeout": str(CONNECT_TIMEOUT_S),
    }
    return [argument for name, value in values.items() for argument in ("-o", f"{name}={value}")]


PID_PATTERN = '"" | *[!0-9]* | 0* | 1'


def _marker(token: str) -> str:
    """Path of the file that records the process group of a command on its host."""
    return f'"$HOME"/{COMMANDS_DIRECTORY}/{token}'


def bounded(script: str, limit: float, token: str) -> str:
    """Shell script that runs a command under a time limit and records its process group."""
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
    """Shell script that stops the process group of a bounded command on a host."""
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


class SignalStop(KeyboardInterrupt):
    """Stop of a tunnel by SIGTERM or SIGHUP."""

    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"signal {signum}")


@contextmanager
def _signal_stops() -> Iterator[None]:
    """Raise SignalStop on a tunnel stop signal within the block."""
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
    """Kill the process group of a command, unless the group is gone or another user's."""
    # A group of this user never refuses the signal: EPERM means its ID now names another
    # user's group, so the command's own group is gone.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)


class _Output:
    """Collected output of an ssh process, with the start report of the command removed."""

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
        """Wait for both output streams to end and return whether they did."""
        deadline = None if timeout is None else time.monotonic() + timeout
        for thread in self._threads:
            thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
        return not any(thread.is_alive() for thread in self._threads)

    @property
    def stdout(self) -> bytes:
        """Standard output collected so far."""
        return bytes(self._stdout)

    @property
    def stderr(self) -> bytes:
        """Standard error collected so far."""
        return bytes(self._stderr)


def _await(
    process: subprocess.Popen[bytes],
    output: _Output,
    timeout: float,
    interruption: Interruption | None,
    token: str,
    reached: str,
) -> None:
    """Wait for the process to end, and raise on the timeout or an interruption."""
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


def _end(process: subprocess.Popen[bytes]) -> None:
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
    """Standard input of a command: a payload file, nothing, or a pipe with its feed end."""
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
    """Feed the standard input of a command once the command has started."""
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
    """Counter of the SSH connections that may start at once."""

    def __init__(self, slots: int) -> None:
        self.slots = slots
        self._free = slots
        self._changed = threading.Condition()

    def acquire(self, count: int, timeout: float | None) -> bool:
        """Take startup slots, and return False when none come free in time."""
        with self._changed:
            if not self._changed.wait_for(lambda: self._free >= count, timeout):
                return False
            self._free -= count
            return True

    def release(self, count: int) -> None:
        """Return startup slots."""
        with self._changed:
            self._free += count
            self._changed.notify_all()


_startups: _Startups | None = _Startups(STARTUPS)


def limit_startups(slots: int | None) -> None:
    """Set the number of SSH connections that start at once, or lift the limit."""
    global _startups
    _startups = None if slots is None else _Startups(slots)


class _Startup:
    """Startup slots held by one command until it starts."""

    def __init__(self, limit: _Startups | None, count: int) -> None:
        self._limit = limit
        self._count = 0 if limit is None else min(count, limit.slots)
        self._lock = threading.Lock()
        self._held = False

    def acquire(self, interruption: Interruption | None, token: str, message: str) -> None:
        """Take the startup slots of the command, or raise when it is cancelled first."""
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
        """Return the startup slots of the command when it holds them."""
        with self._lock:
            held, self._held = self._held, False
        if held and self._limit is not None:
            self._limit.release(self._count)


@dataclass
class _Attempt:
    """Outcome of one ssh attempt at a command."""

    returncode: int
    stdout: bytes
    stderr: bytes
    started: bool
    unanswered: bool
    began: float
    fed: list[BaseException]


_watcher: Callable[[str, str], None] | None = None


def watch(watcher: Callable[[str, str], None] | None) -> None:
    """Set the callback told of each command that starts on a host."""
    global _watcher
    _watcher = watcher


class SSH:
    """SSH client for the hosts of a fleet, with a private log for each host."""

    def __init__(self, env: Mapping[str, str], logs: Path):
        self.env = env
        self.client_env = {name: value for name, value in os.environ.items() if name in CLIENT_KEYS}
        store = env.get("NARWHAL_SSH_KNOWN_HOSTS", "")
        if not store or not Path(store).is_file():
            raise ValueError("NARWHAL_SSH_KNOWN_HOSTS must name the supplied known-hosts file")
        trusted = Path(store).resolve()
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
        self._startups = 2 if env.get("NARWHAL_SSH_JUMP") else 1
        if jump := env.get("NARWHAL_SSH_JUMP"):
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
        """Path of the command log of a host."""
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
        """Environment of the ssh client, with an askpass helper for a host with a password."""
        if not host.password_env:
            yield dict(self.client_env)
            return
        with tempfile.TemporaryDirectory(dir=self.logs, prefix=".askpass-") as folder:
            channel = Path(folder) / "password"
            os.mkfifo(channel, 0o600)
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
        """Run a script on a host within the time limit of its stage and return its output."""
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
        """Wait before a retry, and return False when the command is cancelled."""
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
        """Stop a running command on its host."""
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
                        _kill_group(process)
                log.write(f"exit={process.returncode}\n" + output.decode(errors="replace"))
            except (OSError, subprocess.SubprocessError) as error:
                log.write(f"the command may still run until its time limit: {error}\n")

    def cancel(self) -> None:
        """Kill every running command and stop it on its host."""
        with self._lock:
            running = dict(self._running)
            for pausing in self._pausing.values():
                pausing.set()
        for _, _, _, process in running.values():
            _kill_group(process)
        stops = [
            threading.Thread(target=self.stop, args=(host, stage, operation, token))
            for token, (host, stage, operation, _) in running.items()
        ]
        for stop in stops:
            stop.start()
        for stop in stops:
            stop.join()

    def shell(self, host: Host, script: str) -> None:
        """Run a script on a host in an interactive terminal."""
        with self._record(host, "role shell") as log, self._client(host) as client:
            log.write(script + "\n")
            log.flush()
            args = [*self._arguments(host, ["-t"], prompts=True), "sh -c " + shlex.quote(script)]
            result = subprocess.run(args, env=client)
            log.write(f"exit={result.returncode}\n")
        if result.returncode:
            raise RemoteError(host.id, "shell", "role shell", self.log(host))

    def tunnel(self, host: Host, forwards: list[str]) -> None:
        """Hold TCP forwards to a host until the process is stopped."""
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
        """Forward local Unix sockets to addresses reached from a host for the block."""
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
    """Open socket forwards to a host and the ssh process that holds them."""

    sockets: Mapping[str, Path]
    process: subprocess.Popen[bytes]
    host: str
    stage: str
    operation: str
    log: Path

    def check(self) -> None:
        """Raise when the ssh process of the forwards has exited."""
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
    """Results of a function over items, run in parallel and cancelled together on a failure."""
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
