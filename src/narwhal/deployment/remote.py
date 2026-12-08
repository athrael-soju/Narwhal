"""Steps run on a deployment host over SSH, in the host image."""

from __future__ import annotations

import base64
import binascii
import re
import shlex
import subprocess
import tempfile
import uuid
import zlib
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import IO, Any

from narwhal.contracts import canonical_digest
from narwhal.files import digest as file_digest
from narwhal.files import write_private

from . import credential_files
from .spec.hosts import HOST_CAUSE, SSH, Host
from .spec.role_env import ENV_DIRECTORY, env_file

FILE = "narwhal-file "
FILE_GZ = "narwhal-file-gz "
FILE_GZ_LIMIT = 1024 * 1024 * 1024
STATUS = "narwhal-status "
LAST = "narwhal-last "
STREAM = "narwhal-stream "
_RELATIVE = re.compile(r"(?:[A-Za-z0-9_.+-]+/)*[A-Za-z0-9_.+-]+")


class StepFailed(RuntimeError):
    """Failure of a step command on a host."""

    def __init__(self, host: str, operation: str, status: int, cause: str, log: Path) -> None:
        self.host = host
        self.context = {"host": host, "exit_status": status, "log": str(log)}
        detail = f": {cause}" if cause else ""
        super().__init__(f"{host}: {operation} exited {status}{detail}; inspect {log}")


DOCKER_SOCKET = "/var/run/docker.sock"
EVENTS_ROOT = "/tmp/narwhal-"
SHM_MOUNT = "/dev/shm:rw,nosuid,nodev,size=64m"
_GPUS = ("cuda", "rocm", "auto")
_NO_SOCKET = (
    f"{DOCKER_SOCKET} is not a socket; the host steps run in the narwhal-host image through "
    "the Docker daemon there"
)


@dataclass(frozen=True)
class Container:
    """Host image container with the host access granted to a step."""

    image: str
    remote_dir: str
    paths: tuple[str, ...] = ()
    writable: tuple[str, ...] = ()
    events: bool = False
    gpus: str | None = None
    rdma: bool = False
    pid_host: bool = False
    passed: tuple[str, ...] = field(default=())

    def __post_init__(self) -> None:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.image):
            raise ValueError(f"the host image must be an image ID, not {self.image!r}")
        if self.gpus is not None and self.gpus not in _GPUS:
            raise ValueError(f"gpus must be one of {', '.join(_GPUS)}, not {self.gpus!r}")
        for path in (*self.paths, *self.writable):
            if not path.startswith("/") or ":" in path or "," in path:
                raise ValueError(f"{path!r} must be an absolute path without ':' or ','")


def options(container: Container, *, home: str | None = None) -> str:
    """Shell lines that build the docker run options of a container."""
    base = shlex.quote(home) if home else '"$HOME"'
    socket = shlex.quote(DOCKER_SOCKET)
    lines = [
        f"home={base}",
        f'root="$home"/{shlex.quote(container.remote_dir)}',
        'mkdir -p "$root"',
        f"test -S {socket} || fail {shlex.quote(_NO_SOCKET)}",
        "uid=$(id -u)",
        "gid=$(id -g)",
        'set -- --network host --userns host --user "$uid:$gid" '
        f'--group-add "$(stat -c %g {socket})" -e HOME="$home" '
        f'-v {socket}:{socket} -v /dev:/dev:ro -v "$root:$root"',
        f'set -- "$@" --tmpfs {SHM_MOUNT}',
        'set -- "$@" -e NARWHAL_HOST_DEV="$(stat -c %d /dev 2>/dev/null || true)"',
    ]
    if container.events:
        lines += [
            f'events={shlex.quote(EVENTS_ROOT)}"$uid"',
            '(umask 077 && mkdir -p "$events")',
            'set -- "$@" -v "$events:$events"',
        ]
    for path in container.paths:
        quoted = shlex.quote(path)
        lines.append(f'if test -e {quoted}; then set -- "$@" -v {quoted}:{quoted}:ro; fi')
    for path in container.writable:
        quoted = shlex.quote(path)
        lines.append(f'if test -e {quoted}; then set -- "$@" -v {quoted}:{quoted}; fi')
    rocm = (
        'for device in /dev/kfd /dev/dri; do if test -e "$device"; then '
        'set -- "$@" --device "$device"; fi; done\n'
        'for node in /dev/kfd /dev/dri/renderD*; do if test -e "$node"; then '
        'set -- "$@" --group-add "$(stat -c %g "$node")"; fi; done'
    )
    if container.gpus == "cuda":
        lines.append('set -- "$@" --gpus all')
    elif container.gpus == "rocm":
        lines.append(rocm)
    elif container.gpus == "auto":
        lines.append(
            f"if test -e /dev/kfd; then\n{rocm}\n"
            'elif test -e /dev/nvidiactl; then set -- "$@" --gpus all; fi'
        )
    if container.rdma:
        lines.append(
            'for device in /dev/infiniband/*; do if test -c "$device"; then '
            'set -- "$@" --device "$device"; fi; done'
        )
        lines.append('set -- "$@" --cap-add IPC_LOCK --ulimit memlock=-1')
    if container.pid_host:
        lines.append('set -- "$@" --pid host')
    for name in container.passed:
        lines.append(f'set -- "$@" -e {shlex.quote(name)}')
    return "\n".join(lines) + "\n"


def in_image(container: Container, script: str) -> str:
    """Script that runs another script in a host image container."""
    name = f"narwhal-step-{uuid.uuid4().hex[:16]}"
    return f"""set -eu
umask 077
fail() {{ printf '{HOST_CAUSE}%s\\n' "$1" >&2; exit 4; }}
{options(container)}name={name}
trap 'docker rm --force "$name" > /dev/null 2>&1 || true' EXIT
trap 'trap "" TERM HUP INT; exit 143' TERM HUP INT
exec 3<&0
docker run --rm -i --pull never --name "$name" -w "$home" "$@" {container.image} \\
  sh -c {shlex.quote(script)} narwhal-step <&3 &
status=0
wait "$!" || status=$?
trap - EXIT
exit "$status"
"""


def detached(container: Container, name: str, argv: Sequence[str]) -> str:
    """Shell lines that start a command in a named detached container."""
    if not re.fullmatch(r"narwhal-[a-z0-9][a-z0-9_.-]*", name):
        raise ValueError(f"container name {name!r} must start with narwhal-")
    return (
        options(container)
        + f"docker rm --force {name} > /dev/null 2>&1 || true\n"
        + f'docker run --detach --pull never --name {name} -w "$root" "$@" {container.image} '
        + shlex.join(argv)
        + " > /dev/null\n"
    )


CREDENTIAL_ROOT = "runs/deployment/credentials"
_MOUNT_FLAGS = {"-v": "-v", "--volume": "-v", "--tmpfs": "--tmpfs", "--mount": "--mount"}


def launch_root(run_id: str) -> str:
    """Directory of the engine launch directories within the run directory of a host."""
    return f"runs/deploy/{run_id}/stages/engine-prepare"


def hidden_directories(root: str, run_id: str) -> tuple[str, ...]:
    """Directories of a host's run directory that a supervised container does not see."""
    return (f"{root}/{ENV_DIRECTORY}", f"{root}/{CREDENTIAL_ROOT}", f"{root}/{launch_root(run_id)}")


def mount_layout() -> str:
    """Digest of the mounts that supervised_argv gives a container, apart from their paths.

    It covers the -v, --volume, --tmpfs and --mount options of a container with read-only and
    writable host paths and the events directory, and the prefix of the events directory. A
    supervised stage records it, and starts its container again when it changes.
    """
    root = "/home/user/remote"
    container = Container(
        "sha256:" + "0" * 64,
        "remote",
        paths=("/placeholder/model",),
        writable=("/placeholder/run",),
        events=True,
    )
    script = supervised_argv(
        container,
        "narwhal-unit",
        "run",
        ("unit",),
        "/home/user",
        f"{root}/unit.env",
        1,
        hidden_directories(root, "run"),
        f"{root}/{CREDENTIAL_ROOT}/unit",
        (),
        (f"{root}/{launch_root('run')}/launch",),
    )[2]
    return canonical_digest({"mounts": mount_options(script), "events": EVENTS_ROOT})


def mount_options(script: str) -> list[list[str]]:
    """Mount options, with the option name and its value, that a docker run script passes."""
    head, run = script.split("exec docker run ", 1)
    found = []
    for line in [*(line for line in head.splitlines() if "set -- " in line), run]:
        lexer = shlex.shlex(line, posix=True, punctuation_chars=";")
        lexer.whitespace_split = True
        words = list(lexer)
        for index, word in enumerate(words):
            name, equals, value = word.partition("=")
            if name not in _MOUNT_FLAGS:
                continue
            if not equals:
                value = words[index + 1] if index + 1 < len(words) else ""
            found.append([_MOUNT_FLAGS[name], value])
    return found


# Ends a host script with an error when Docker does not respond.
REQUIRE_DOCKER = (
    "docker version > /dev/null 2>&1 || "
    f"{{ echo '{HOST_CAUSE}the SSH user cannot reach the Docker daemon' >&2; exit 4; }}"
)


def supervised_argv(
    container: Container,
    name: str,
    run_id: str,
    argv: Sequence[str],
    home: str,
    environment_file: str,
    stop_timeout_s: int,
    hidden: Sequence[str],
    credential_directory: str,
    credentials: Collection[str],
    exposed: Sequence[str] = (),
) -> tuple[str, ...]:
    """Command that starts a restarting container labeled with the run.

    The container reads its environment from the environment file and loads the files of the
    credential directory, mounted read-only, into the environment of its command. The command
    exits with status 1 when a required credential file is missing or empty. An empty read-only
    file system covers each hidden directory, such as the one that holds the credential
    directories of the host's other processes, and each exposed directory inside one is mounted
    back read-write. Docker refuses to start the container when an exposed directory is missing.
    Raises ValueError for a mounted path that holds ',' or ':', which Docker's mount syntax
    cannot express.
    """
    from .pipeline.supervision import RUN_LABEL

    for path in (*hidden, *exposed, credential_directory):
        if "," in path or ":" in path:
            raise ValueError(
                f"Docker cannot mount {path}, whose path holds ',' or ':'; give the SSH user a "
                "home directory without them"
            )
    covers = "".join(f"--tmpfs {shlex.quote(path + ':ro')} " for path in hidden)
    # Unlike -v, --mount does not create a missing source directory as root.
    covers += "".join(
        f"--mount {shlex.quote(f'type=bind,src={path},dst={path}')} " for path in exposed
    )
    mount = f"{credential_directory}:{credential_files.MOUNT}:ro"
    loaded = shlex.join(credential_files.command(argv, credentials))
    script = (
        f"fail() {{ printf '{HOST_CAUSE}%s\\n' \"$1\" >&2; exit 4; }}\n"
        + options(container, home=home)
        + f"docker stop {name} > /dev/null 2>&1 || true\n"
        + f"docker rm --force {name} > /dev/null 2>&1 || true\n"
        + "exec docker run --detach --init --pull never --restart on-failure "
        + f"--stop-timeout {int(stop_timeout_s)} --name {name} "
        + f"--label {RUN_LABEL}={run_id} --env-file {shlex.quote(environment_file)} "
        + f"{covers}-v {shlex.quote(mount)} "
        + f'-w "$root" "$@" {container.image} {loaded}'
    )
    return ("/bin/sh", "-c", script, "sh")


def source_env(role: str) -> str:
    """Shell command that loads a role's environment file from the run directory.

    The command exits with status 4 and a host cause line when the file is missing.
    """
    path = shlex.quote(env_file(role))
    cause = shlex.quote(f"{HOST_CAUSE}{env_file(role)} is missing; run the roles stage again")
    return f"{{ test -f {path} || {{ echo {cause} >&2; exit 4; }}; . ./{path}; }}"


def shell_script(container: Container, role: str) -> str:
    """Script that opens an interactive shell in the host image with a role environment loaded."""
    inner = f"set +x; {source_env(role)} && exec bash --noprofile --norc -i"
    return (
        f"fail() {{ printf '{HOST_CAUSE}%s\\n' \"$1\" >&2; exit 4; }}\n"
        + options(container)
        + f'exec docker run --rm -it --pull never -w "$root" "$@" {container.image} '
        + f"sh -c {shlex.quote(inner)}"
    )


def prelude(remote_dir: str, role: str | None = None) -> str:
    """Opening lines of a host script, with the helpers that return files."""
    script = f"""set -eu
umask 077
fail() {{ printf '{HOST_CAUSE}%s\\n' "$1" >&2; exit 4; }}
emit() {{
  test -f "$2" && test ! -L "$2" || fail "$2 is missing or not a regular file"
  printf '{FILE}%s %s\\n' "$1" "$(base64 -w 0 < "$2")"
}}
emit_if() {{ if test -e "$2"; then emit "$1" "$2"; fi; }}
emit_tree() {{
  if test -d "$2"; then
    (cd "$2" && find . -type f | sort) | while IFS= read -r path; do
      emit "$1${{path#./}}" "$2/${{path#./}}"
    done
  fi
}}
cd {shlex.quote(remote_dir)}
"""
    if role is not None:
        script += f"""set +x
{source_env(role)}
"""
    return script


def _gunzip(data: bytes) -> bytes:
    inflater = zlib.decompressobj(wbits=31)
    found = inflater.decompress(data, FILE_GZ_LIMIT + 1)
    if len(found) > FILE_GZ_LIMIT or inflater.unconsumed_tail:
        raise ValueError("it expands past the limit")
    if not inflater.eof or inflater.unused_data:
        raise ValueError("its gzip stream is incomplete or followed by more data")
    return found


def files(output: str) -> dict[str, bytes]:
    """Files returned by a host as narwhal-file lines in its output."""
    found = {}
    for line in output.splitlines():
        prefix = next((p for p in (FILE, FILE_GZ) if line.startswith(p)), None)
        if prefix is None:
            continue
        name, _, data = line[len(prefix) :].partition(" ")
        if not _RELATIVE.fullmatch(name) or ".." in PurePosixPath(name).parts:
            raise ValueError(f"the host returned a file with the unsafe name {name!r}")
        try:
            content = base64.b64decode(data, validate=True)
            found[name] = _gunzip(content) if prefix == FILE_GZ else content
        except (binascii.Error, ValueError, zlib.error):
            raise ValueError(f"the host returned {name} in an unreadable form") from None
    return found


def write(directory: Path, returned: Mapping[str, bytes]) -> None:
    """Write returned files into a private directory."""
    for name, data in sorted(returned.items()):
        path = directory / name
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private(path, data)


@dataclass(frozen=True)
class Step:
    """One command to run on a host, with the files it returns."""

    host: Host
    stage: str
    operation: str
    remote_dir: str
    role: str | None
    command: str
    workdir: str | None = None
    returns: Mapping[str, str] | None = None
    on_failure: str = ""
    container: Container | None = None


def run(ssh: SSH, step: Step, directory: Path) -> str:
    """Run a step on its host, write the files it returns and return its output."""
    script = prelude(step.remote_dir, step.role)
    if step.workdir is not None:
        workdir = PurePosixPath(step.workdir)
        script += (
            f"mkdir -p {shlex.quote(str(workdir.parent))}\nmkdir {shlex.quote(str(workdir))}\n"
        )
    script += f"""errors=$(mktemp) || exit 4
set +e
output=$({step.command} 2> "$errors")
status=$?
set -e
error=$(cat "$errors"); rm -f "$errors"
printf '%s\\n' "$output" >&2
printf '%s\\n' "$error" >&2
printf '{STREAM}%s\\n' "$(printf '%s' "$output" | base64 -w 0)"
printf '{STATUS}%s\\n' "$status"
cause=$(printf '%s\\n' "$error" | grep -v '^[[:space:]]*$' | tail -n 1)
test -n "$cause" || cause=$(printf '%s\\n' "$output" | grep -v '^[[:space:]]*$' | tail -n 1)
printf '{LAST}%s\\n' "$cause"
"""
    if step.on_failure:
        script += f'if test "$status" != 0; then {step.on_failure}; fi\n'
    for name, path in (step.returns or {}).items():
        if name.endswith("/"):
            script += f"emit_tree {shlex.quote(name)} {shlex.quote(path)}\n"
        else:
            script += f"emit_if {shlex.quote(name)} {shlex.quote(path)}\n"
    if step.container is not None:
        script = in_image(step.container, script)
    output = ssh.run(step.host, step.stage, step.operation, script)
    returned = files(output)
    write(directory, returned)
    status, last, stream = 0, "", ""
    for line in output.splitlines():
        if line.startswith(STATUS):
            status = int(line[len(STATUS) :])
        elif line.startswith(LAST):
            last = line[len(LAST) :]
        elif line.startswith(STREAM):
            stream = base64.b64decode(line[len(STREAM) :]).decode(errors="replace")
    if status:
        raise StepFailed(step.host.id, step.operation, status, last, ssh.log(step.host))
    return stream


def upload(ssh: SSH, host: Host, stage: str, source: Path, target: str) -> None:
    """Copy a file to a new path on a host."""
    expected = file_digest(source)
    path = shlex.quote(target)
    temporary = shlex.quote(f"{target}.part-{expected[:16]}")
    script = f"""set -eu
umask 077
fail() {{ printf '{HOST_CAUSE}%s\\n' "$1" >&2; exit 4; }}
mkdir -p "$(dirname {path})"
temporary={temporary}
trap 'rm -f "$temporary"' EXIT
(set -C; cat > "$temporary")
test "$(sha256sum "$temporary" | cut -d' ' -f1)" = {expected} ||
  fail {shlex.quote(f"{target} arrived with another SHA-256")}
ln "$temporary" {path} || fail {shlex.quote(f"{target} already exists")}
"""
    ssh.run(host, stage, f"copy {source.name}", script, payload=source)


def replace(ssh: SSH, host: Host, stage: str, source: Path, target: str) -> None:
    """Copy a file over a path on a host."""
    expected = file_digest(source)
    path = shlex.quote(target)
    temporary = shlex.quote(f"{target}.part-{expected[:16]}")
    script = f"""set -eu
umask 077
fail() {{ printf '{HOST_CAUSE}%s\\n' "$1" >&2; exit 4; }}
mkdir -p "$(dirname {path})"
temporary={temporary}
trap 'rm -f "$temporary"' EXIT
rm -f "$temporary"
(set -C; cat > "$temporary")
test "$(sha256sum "$temporary" | cut -d' ' -f1)" = {expected} ||
  fail {shlex.quote(f"{target} arrived with another SHA-256")}
mv -f "$temporary" {path}
"""
    ssh.run(host, stage, f"replace {source.name}", script, payload=source)


class SSHRunner:
    """Command runner that returns the status and streams of a command run on a host."""

    def __init__(self, ssh: SSH, host: Host, stage: str) -> None:
        self.ssh = ssh
        self.host = host
        self.stage = stage

    def __call__(
        self, argv: Sequence[str], *, input: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Run a command on the host and return its status and streams."""
        command = shlex.join(argv)
        script = f"""set -u
out=$(mktemp) && err=$(mktemp) || exit 4
trap 'rm -f "$out" "$err"' EXIT
{command} {"" if input is not None else "< /dev/null "}> "$out" 2> "$err"
status=$?
printf '{STATUS}%s\\n' "$status"
printf '{FILE}stdout %s\\n' "$(base64 -w 0 < "$out")"
printf '{FILE}stderr %s\\n' "$(base64 -w 0 < "$err")"
"""
        with tempfile.TemporaryDirectory(prefix="narwhal-input-") as folder:
            payload = None
            if input is not None:
                payload = Path(folder) / "input"
                write_private(payload, input.encode())
            output = self.ssh.run(self.host, self.stage, f"run {argv[0]}", script, payload=payload)
        streams = files(output)
        status = next(
            (int(line[len(STATUS) :]) for line in output.splitlines() if line.startswith(STATUS)),
            1,
        )
        return subprocess.CompletedProcess(
            list(argv),
            status,
            streams.get("stdout", b"").decode(errors="replace"),
            streams.get("stderr", b"").decode(errors="replace"),
        )


class ImageShell:
    """Shell that runs each script in the host image of its host."""

    def __init__(self, ssh: SSH, containers: Callable[[Host], Container]) -> None:
        self.ssh = ssh
        self.containers = containers

    def log(self, host: Host) -> Path:
        """Path of the log of a host."""
        return self.ssh.log(host)

    def cancel(self) -> None:
        """Cancel the commands in progress."""
        self.ssh.cancel()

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
        """Run a script on a host in its host image."""
        wrapped = in_image(self.containers(host), script)
        if feed is None:
            return self.ssh.run(host, stage, operation, wrapped, payload=payload, reason=reason)
        return self.ssh.run(
            host, stage, operation, wrapped, payload=payload, reason=reason, feed=feed
        )

    def sample(self, plan: Any, where: str, sample: Any) -> bytes:
        """Measure one fabric sample with its server in a detached host image container."""
        from .capacity import fabric

        for host in (sample.source.host, sample.destination.host):
            fabric._listeners(plan, self, where, host)
        server, client = fabric._client_argv(plan, sample)
        window = fabric.SERVER_WINDOW_S + fabric.TCP_OMIT_S
        window += max(fabric.TCP_DURATION_S, fabric.RDMA_DURATION_S)
        port = plan.test_port
        destination = sample.destination.host
        name = f"narwhal-fabric-{uuid.uuid4().hex[:16]}"
        container = self.containers(destination)
        server_argv = ["timeout", "-k", "5", str(window), *server]
        start = f"""set -eu
umask 077
fail() {{ printf '{HOST_CAUSE}%s\\n' "$1" >&2; exit 4; }}
{detached(container, name, server_argv)}tries=0
until docker exec {name} ss -Hltn "sport = :{port}" 2> /dev/null | grep -q .; do
  test "$(docker inspect --format '{{{{.State.Running}}}}' {name} 2> /dev/null)" = true ||
    fail "the {server[0]} server exited: $(docker logs --tail 1 {name} 2>&1)"
  tries=$((tries + 1))
  test "$tries" -lt {fabric.LISTEN_TENTHS} ||
    fail "the {server[0]} server did not listen on port {port}"
  sleep 0.1
done
"""
        stop = f"""set -u
tries=0
while test "$(docker inspect --format '{{{{.State.Running}}}}' {name} 2> /dev/null)" = true &&
  test "$tries" -lt {fabric.EXIT_TENTHS}; do sleep 0.1; tries=$((tries + 1)); done
docker stop --time 5 {name} > /dev/null 2>&1 || true
docker logs {name} >&2 2>&1 || true
docker rm --force {name} > /dev/null 2>&1 || true
"""
        operation = f"{where} {server[0]} server"
        try:
            self.ssh.run(destination, fabric.FABRIC_EDGE, f"{operation} on {destination.id}", start)
            report = self.run(
                sample.source.host,
                fabric.FABRIC_EDGE,
                f"{where} {client[0]} client on {sample.source.host.id}",
                fabric._prelude(plan.remote_dir)
                + f"""status=0
{shlex.join(client)} || status=$?
test "$status" -eq 0 || fail "the {client[0]} client exited with status $status"
""",
            )
        finally:
            self.ssh.run(destination, fabric.FABRIC_EDGE, f"{operation} stop", stop)
        return report.encode() + b"\n"
