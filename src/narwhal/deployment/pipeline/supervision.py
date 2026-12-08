"""Supervision of long-running processes as process groups or Docker containers."""

from __future__ import annotations

import math
import os
import re
import subprocess
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import ClassVar, Generic, Literal, Protocol, TypeVar

from narwhal import processes

from ...observability.restarts import CONTAINER_ENV
from ..provision import native_engine
from . import stages

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
RUN_ID = re.compile(r"[0-9a-f]{32}")
ENVIRONMENT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
STOP_GRACE_SECONDS = 10
COMMAND_TIMEOUT_SECONDS = 60.0
_CREATE_PRIVATE = (
    'draft=$(mktemp "$1.XXXXXXXX") || exit 1; '
    "trap 'rm -f \"$draft\"' EXIT; trap 'exit 1' HUP INT TERM; "
    'cat > "$draft" && ln -T "$draft" "$1"'
)
_EMPTY_DIRECTORY = 'rm -rf -- "$1" && mkdir -p -m 700 -- "$1"'
State = Literal["running", "restarted", "pending", "stopped", "mismatch"]


def stop_timeout(drain_seconds: float) -> int:
    """Stop timeout in whole seconds of a process with a drain period."""
    if not (math.isfinite(drain_seconds) and drain_seconds >= 0):
        raise ValueError(f"a drain of {drain_seconds!r} seconds is not finite and nonnegative")
    return math.ceil(drain_seconds) + STOP_GRACE_SECONDS


class SupervisionError(ValueError):
    """Failure to start, check or stop a supervised process."""

    pass


class IdentityMismatch(SupervisionError):
    """Running process that differs from the recorded identity."""

    pass


class NotRestarted(SupervisionError):
    """Supervised process that is neither running nor restarted."""

    def __init__(self, detail: str, gone: bool = False) -> None:
        super().__init__(detail)
        self.gone = gone


@dataclass(frozen=True)
class ProcessSpec:
    """Name, command, working directory, log, environment and credentials of a process."""

    name: str
    argv: tuple[str, ...]
    cwd: Path
    log: Path
    environment: Mapping[str, str] = field(default_factory=dict)
    stop_timeout_s: int = STOP_GRACE_SECONDS
    credentials: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not NAME.fullmatch(self.name):
            raise ValueError(f"process name {self.name!r} must match {NAME.pattern}")
        if not self.argv:
            raise ValueError(f"{self.name}: the command is empty")
        if not self.cwd.is_absolute() or not self.log.is_absolute():
            raise ValueError(f"{self.name}: the working directory and log need absolute paths")
        for key, value in {**self.environment, **self.credentials}.items():
            if not ENVIRONMENT_NAME.fullmatch(key):
                raise ValueError(f"{self.name}: invalid environment variable name {key!r}")
            if any(c in value for c in "\n\r\0"):
                raise ValueError(f"{self.name}: environment value of {key} must fit one line")
        if type(self.stop_timeout_s) is not int or self.stop_timeout_s < 1:
            raise ValueError(f"{self.name}: the stop timeout must be whole seconds, at least 1")


@dataclass(frozen=True)
class ProcessGroup:
    """Recorded identity of a supervised process group."""

    pid: int
    boot_id: str
    start_ticks: int
    kind: ClassVar[str] = "process-group"

    def leader(self) -> dict[str, int | str]:
        """Identity of the group leader."""
        return {"pid": self.pid, "boot_id": self.boot_id, "start_ticks": self.start_ticks}

    def record(self) -> dict[str, int | str]:
        """Identity as a record that names its kind."""
        return {"kind": self.kind, **self.leader()}


@dataclass(frozen=True)
class DockerContainer:
    """Recorded identity of a supervised Docker container."""

    container: str
    container_id: str
    image_id: str
    started_at: str
    restarts: int
    kind: ClassVar[str] = "container"

    def record(self) -> dict[str, int | str]:
        """Identity as a record that names its kind."""
        return {
            "kind": self.kind,
            "container": self.container,
            "container_id": self.container_id,
            "image_id": self.image_id,
            "started_at": self.started_at,
            "restarts": self.restarts,
        }


Identity = TypeVar("Identity", ProcessGroup, DockerContainer)


def identity_from_record(record: Mapping[str, object]) -> ProcessGroup | DockerContainer:
    """Identity of a supervised process, read from its record."""

    def text(name: str) -> str:
        value = record.get(name)
        if not isinstance(value, str) or not value.strip():
            raise SupervisionError(f"supervised process identity needs a nonempty {name}")
        return value

    def count(name: str, minimum: int) -> int:
        value = record.get(name)
        if type(value) is not int or value < minimum:
            raise SupervisionError(f"supervised process identity needs {name} >= {minimum}")
        return value

    kind = record.get("kind")
    if kind == ProcessGroup.kind:
        return ProcessGroup(count("pid", 1), text("boot_id"), count("start_ticks", 0))
    if kind == DockerContainer.kind:
        return DockerContainer(
            container=text("container"),
            container_id=text("container_id"),
            image_id=text("image_id"),
            started_at=text("started_at"),
            restarts=count("restarts", 0),
        )
    raise SupervisionError(f"unknown supervised process kind {kind!r}")


@dataclass(frozen=True)
class Observation(Generic[Identity]):
    """State of a supervised process found by a check."""

    state: State
    detail: str
    identity: Identity | None = None
    gone: bool = False


class Supervisor(ABC, Generic[Identity]):
    """Supervisor of the processes of one identity kind."""

    @abstractmethod
    def start(self, spec: ProcessSpec) -> Identity:
        """Start a process and return its identity."""
        ...

    @abstractmethod
    def check(self, recorded: Identity) -> Observation[Identity]:
        """Observe the process behind a recorded identity."""
        ...

    @abstractmethod
    def _terminate(self, recorded: Identity) -> None: ...

    def _release(self, recorded: Identity) -> None:
        pass

    def confirm(self, recorded: Identity, verify: Callable[[Identity], None]) -> Identity:
        """Verify a restarted process and return the identity that now runs."""
        observation = self.check(recorded)
        if observation.state == "running":
            return recorded
        if observation.state != "restarted" or observation.identity is None:
            raise NotRestarted(observation.detail, observation.gone)
        verify(observation.identity)
        again = self.check(observation.identity)
        if again.state != "running":
            raise SupervisionError(f"{observation.detail}; after its check, {again.detail}")
        return observation.identity

    def stop(self, recorded: Identity) -> bool:
        """Stop a process and return whether it was running."""
        observation = self.check(recorded)
        if observation.state == "mismatch":
            raise IdentityMismatch(observation.detail)
        running = observation.state != "stopped"
        if running:
            self._terminate(recorded)
        self._release(recorded)
        return running


class ProcessGroups(Supervisor[ProcessGroup]):
    """Supervisor of local process groups."""

    def __init__(self, grace_seconds: float = STOP_GRACE_SECONDS):
        self.grace_seconds = grace_seconds

    def start(self, spec: ProcessSpec) -> ProcessGroup:
        """Start a detached process group that logs to a private file."""
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        with os.fdopen(os.open(spec.log, flags, 0o600), "w") as output:
            os.fchmod(output.fileno(), 0o600)
            child = subprocess.Popen(
                spec.argv,
                stdout=output,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                cwd=spec.cwd,
                env={**os.environ, **spec.environment, **spec.credentials},
            )
        try:
            leader = native_engine.process_identity(child.pid)
        except BaseException as error:
            self._discard(child, spec, error)
            raise
        return ProcessGroup(
            pid=int(leader["pid"]),
            boot_id=str(leader["boot_id"]),
            start_ticks=int(leader["start_ticks"]),
        )

    @staticmethod
    def _discard(child: subprocess.Popen, spec: ProcessSpec, error: BaseException) -> None:
        owned: dict[int, int] = {}
        try:
            with stages._reaper():
                cleanup = stages._cleanup(
                    child,
                    owned,
                    stages.seconds("NARWHAL_STAGE_CLEANUP_GRACE_SECONDS", 10),
                    stages.seconds("NARWHAL_STAGE_KILL_GRACE_SECONDS", 5),
                )
            stages.write_evidence(
                spec.log.parent / f"{spec.name}-spawn.stage.json",
                {
                    "stage": spec.name,
                    "pid": child.pid,
                    "processes": owned,
                    "boot_id": processes.boot_id(),
                    "status": "cancelled",
                    "cleanup": cleanup,
                },
            )
        except (OSError, ValueError) as cleanup_error:
            error.add_note(f"{spec.name} cleanup: {cleanup_error}")

    def check(self, recorded: ProcessGroup) -> Observation[ProcessGroup]:
        """Observe the process group behind a recorded identity."""
        leader = recorded.leader()
        if native_engine.owns_process(leader):
            return Observation("running", f"process group {recorded.pid} is running", recorded)
        if members := native_engine.group_members(leader):
            return Observation(
                "mismatch",
                f"process group {recorded.pid} lost its leader; surviving group PIDs "
                f"{sorted(members)} require operator inspection",
            )
        return Observation("stopped", f"process group {recorded.pid} is not running")

    def _terminate(self, recorded: ProcessGroup) -> None:
        try:
            native_engine.terminate(recorded.leader(), self.grace_seconds)
        except ValueError as error:
            raise SupervisionError(f"process group {recorded.pid}: {error}") from error


class Runner(Protocol):
    """Callable that runs a command and returns the completed process."""

    def __call__(
        self, argv: Sequence[str], *, input: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Run a command and return the completed process."""
        ...


def run_local(argv: Sequence[str], *, input: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run a command on this machine with a time limit."""
    try:
        return subprocess.run(
            list(argv),
            input=input,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError as error:
        return subprocess.CompletedProcess(list(argv), 127, "", f"{argv[0]}: {error.strerror}")


def _output(result: subprocess.CompletedProcess[str]) -> str:
    return (result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}")[-2000:]


def _missing(result: subprocess.CompletedProcess[str]) -> bool:
    """Whether `docker inspect` found no container."""
    output = (result.stderr + result.stdout).lower()
    return "no such container" in output or "no such object" in output


RUN_LABEL = "io.narwhal.run"
_INSPECT = (
    "{{.Id}}\n{{.Image}}\n{{.State.Status}}\n{{.State.Running}}\n{{.State.Restarting}}\n"
    "{{.State.StartedAt}}\n{{.RestartCount}}\n"
    '{{index .Config.Labels "' + RUN_LABEL + '"}}'
)


@dataclass(frozen=True)
class _ContainerState:
    container_id: str
    image_id: str
    status: str
    running: bool
    restarting: bool
    started_at: str
    restarts: int
    run: str


class Containers(Supervisor[DockerContainer]):
    """Supervisor of the Docker containers of one run."""

    def __init__(self, run_id: str, runner: Runner = run_local):
        if not RUN_ID.fullmatch(run_id):
            raise ValueError("run ID must be 32 lowercase hexadecimal characters")
        self.run_id = run_id
        self.runner = runner

    def name(self, name: str) -> str:
        """Container name of a process of this run."""
        if not NAME.fullmatch(name):
            raise ValueError(f"process name {name!r} must match {NAME.pattern}")
        return f"narwhal-{self.run_id}-{name}"

    def start(
        self, spec: ProcessSpec, *, environment_file: str = "", credential_directory: str = ""
    ) -> DockerContainer:
        """Start a container and return its identity.

        The environment file contains the environment and is removed after the start. The
        credential directory contains one private file for each credential and stays for the
        container's restarts.
        """
        name = self.name(spec.name)
        if credential_directory:
            self._run(
                ["sh", "-c", _EMPTY_DIRECTORY, "sh", credential_directory],
                f"create {credential_directory}",
            )
            for key, value in sorted(spec.credentials.items()):
                path = f"{credential_directory}/{key}"
                self._run(["sh", "-c", _CREATE_PRIVATE, "sh", path], f"create {path}", input=value)
        elif spec.credentials:
            raise SupervisionError(f"{name}: name the directory of its credentials")
        if environment_file:
            self._run(
                ["sh", "-c", _CREATE_PRIVATE, "sh", environment_file],
                f"create {environment_file}",
                input="".join(
                    f"{key}={value}\n"
                    for key, value in sorted({**spec.environment, CONTAINER_ENV: name}.items())
                ),
            )
        try:
            started = self._run(list(spec.argv), f"start {name}")
        finally:
            if environment_file:
                self._remove(environment_file)
        lines = started.stdout.split()
        container_id = lines[-1] if lines else ""
        state = self._inspect(name)
        if state is None or state.container_id != container_id:
            raise SupervisionError(f"{name} is not the container this start created")
        if not state.running or state.restarts:
            self._stop(state.container_id, name)
            raise SupervisionError(
                f"{name} did not keep running after its start ({state.status}, "
                f"{state.restarts} automatic restarts); docker logs {name} holds its output"
            )
        return DockerContainer(
            name, state.container_id, state.image_id, state.started_at, state.restarts
        )

    def discard(self, name: str) -> bool:
        """Stop and remove the container of a process when this run owns it."""
        return self._discard(self.name(name))

    def _discard(self, name: str) -> bool:
        state = self._inspect(name)
        if state is None or state.run != self.run_id:
            return False
        self._stop(state.container_id, name)
        self._rm(state.container_id, name)
        return True

    def halt(self, name: str) -> str | None:
        """Stop the running container of a process of this run, keep it and return its ID."""
        container = self.name(name)
        state = self._inspect(container)
        if state is None or state.run != self.run_id or not (state.running or state.restarting):
            return None
        self._stop(state.container_id, container)
        return state.container_id

    def resume(self, name: str, container_id: str) -> bool:
        """Start a halted container again while it is still the container of the process."""
        container = self.name(name)
        state = self._inspect(container)
        if state is None or state.container_id != container_id or state.running:
            return False
        self._run(["docker", "start", container_id], f"start {container} again")
        return True

    def remove(self, name: str, container_id: str) -> bool:
        """Remove a halted container while it is still the container of the process."""
        container = self.name(name)
        state = self._inspect(container)
        if state is None or state.container_id != container_id:
            return False
        self._stop(container_id, container)
        self._rm(container_id, container)
        return True

    def running(self, name: str) -> bool:
        """Whether the container of a process of this run is running or restarting."""
        state = self._inspect(self.name(name))
        if state is None or state.run != self.run_id:
            return False
        return state.running or state.restarting

    def check(self, recorded: DockerContainer) -> Observation[DockerContainer]:
        """Observe the container behind a recorded identity."""
        name = recorded.container
        if not name.startswith(f"narwhal-{self.run_id}-"):
            raise SupervisionError(f"{name} does not belong to run {self.run_id}")
        state = self._inspect(name)
        if state is None:
            return Observation("stopped", f"no container {name} exists", gone=True)
        if state.container_id != recorded.container_id or state.run != self.run_id:
            return Observation(
                "mismatch",
                f"{name} is container {state.container_id[:12]}, not the recorded "
                f"{recorded.container_id[:12]}: it was started again after the record",
            )
        if state.restarts < recorded.restarts and state.started_at == recorded.started_at:
            return Observation(
                "mismatch",
                f"{name} reports {state.restarts} automatic restarts, fewer than the recorded "
                f"{recorded.restarts}",
            )
        if state.restarting:
            return Observation("pending", f"{name} is restarting")
        if not state.running:
            return Observation(
                "stopped", f"{name} is {state.status}; docker logs {name} holds its output"
            )
        if state.started_at == recorded.started_at:
            return Observation("running", f"{name} is running", recorded)
        how = (
            f"{state.restarts - recorded.restarts} automatic restarts"
            if state.restarts > recorded.restarts
            else "restarted by hand"
        )
        return Observation(
            "restarted",
            f"{name} restarted since the record ({how}); its start at {state.started_at} "
            "needs its check",
            replace(recorded, started_at=state.started_at, restarts=state.restarts),
        )

    def _terminate(self, recorded: DockerContainer) -> None:
        self._stop(recorded.container_id, recorded.container)

    def _release(self, recorded: DockerContainer) -> None:
        self._rm(recorded.container_id, recorded.container)

    def _stop(self, container_id: str, name: str) -> None:
        stopped = self.runner(["docker", "stop", container_id])
        if stopped.returncode and self._inspect_id(container_id) not in (None, False):
            raise SupervisionError(f"could not stop {name}: {_output(stopped)}")

    def _rm(self, container_id: str, name: str) -> None:
        removed = self.runner(["docker", "rm", container_id])
        if removed.returncode and self._inspect_id(container_id) is not None:
            raise SupervisionError(f"could not remove {name}: {_output(removed)}")

    def _inspect_id(self, container_id: str) -> bool | None:
        result = self.runner(["docker", "inspect", "--format", "{{.State.Running}}", container_id])
        if result.returncode:
            if _missing(result):
                return None
            raise SupervisionError(f"could not read container {container_id}: {_output(result)}")
        return result.stdout.strip() == "true"

    def _remove(self, path: str) -> None:
        self._run(["rm", "-f", "--", path], f"remove {path}")

    def _run(
        self, argv: list[str], action: str, *, input: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        result = self.runner(argv, input=input)
        if result.returncode:
            raise SupervisionError(f"could not {action}: {_output(result)}")
        return result

    def _inspect(self, name: str) -> _ContainerState | None:
        result = self.runner(
            ["docker", "inspect", "--type", "container", "--format", _INSPECT, name]
        )
        if result.returncode:
            if _missing(result):
                return None
            raise SupervisionError(f"could not read {name}: {_output(result)}")
        fields = result.stdout.rstrip("\n").split("\n")
        if len(fields) != 8:
            raise SupervisionError(f"docker inspect reported {name} in {len(fields)} fields, not 8")
        try:
            restarts = int(fields[6])
        except ValueError as error:
            raise SupervisionError(f"docker inspect reported {name} with {error}") from error
        return _ContainerState(
            container_id=fields[0],
            image_id=fields[1],
            status=fields[2],
            running=fields[3] == "true",
            restarting=fields[4] == "true",
            started_at=fields[5],
            restarts=restarts,
            run=fields[7],
        )


def check_docker_host(runner: Runner = run_local) -> list[str]:
    """Problems that keep this user from supervising containers with Docker."""
    info = runner(["docker", "info", "--format", "{{json .SecurityOptions}}"])
    if info.returncode == 127:
        return ["docker is not installed; install Docker Engine"]
    if info.returncode:
        return [
            f"the user cannot reach the Docker daemon: {_output(info)}; add it to the docker group"
        ]
    options = info.stdout
    problems = []
    if "name=rootless" in options:
        problems.append("Docker runs rootless; run Docker Engine as root")
    if "name=userns" in options:
        problems.append("Docker remaps user namespaces; turn userns-remap off")
    return problems
