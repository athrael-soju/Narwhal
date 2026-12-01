"""Steps that `narwhal deploy run` runs on a host, in the release's `narwhal-host` image.

A step runs one command in a container of the host image, in the deployment directory the `images`
stage filled, with the role file loaded. The container sees the host's network, its Docker daemon
through the socket, its `/dev` read-only, and the deployment directory and each engine's model and
run directory at their host paths, so a path the step hands the daemon names the same file on the
host. The step's output goes to the host log, and the files it names come back to the stage's
attempt directory on the workstation, including the evidence of a failed step. `SSHRunner` lets a
supervisor run its commands on the host itself, and `ImageShell` runs any host script in the image,
as the fabric stages need.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
import shlex
import subprocess
import tempfile
import uuid
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import IO, Any

from .hosts import HOST_CAUSE, SSH, Host, write_private

FILE = "narwhal-file "
# A file returned gzip-compressed, as a Kubernetes gate Job returns its files, so evidence that
# grows with the engines, such as a first-token calibration, fits the Job's log.
FILE_GZ = "narwhal-file-gz "
# The most a compressed file may expand to. A returned file is evidence, not a model.
FILE_GZ_LIMIT = 1024 * 1024 * 1024
STATUS = "narwhal-status "
LAST = "narwhal-last "
STREAM = "narwhal-stream "
# A returned file's path, relative to the attempt directory.
_RELATIVE = re.compile(r"(?:[A-Za-z0-9_.+-]+/)*[A-Za-z0-9_.+-]+")


class StepFailed(RuntimeError):
    """A command of a step exited non-zero. The files it left are in the attempt directory."""

    def __init__(self, host: str, operation: str, status: int, cause: str, log: Path) -> None:
        self.host = host
        self.context = {"host": host, "exit_status": status, "log": str(log)}
        detail = f": {cause}" if cause else ""
        super().__init__(f"{host}: {operation} exited {status}{detail}; inspect {log}")


# The Docker socket the host image reaches the daemon through. Rootless Docker, whose socket
# is elsewhere, is not supported: the image refuses its remapped user namespace.
DOCKER_SOCKET = "/var/run/docker.sock"
# Where a container of the host image reads the host's KV event sockets, at the host's path:
# an engine's launch binds a directory below it into the engine container.
EVENTS_ROOT = "/tmp/narwhal-"
# `auto` passes whichever accelerators the host has, for steps before any launch record names
# them, such as discovery.
_GPUS = ("cuda", "rocm", "auto")
_NO_SOCKET = (
    f"{DOCKER_SOCKET} is not a socket; the host steps run in the narwhal-host image through "
    "the Docker daemon there"
)


@dataclass(frozen=True)
class Container:
    """How one host runs a step in the host image.

    `image` is the image ID the `images` stage found on the host. `remote_dir` is the deployment
    directory below the SSH user's home. `paths` are host directories the step reads at their own
    path, such as each engine's model and run directory. `writable` are the ones it also writes,
    such as the lease directory. `events` binds the user's KV event root. `gpus` passes the host's
    accelerators (`cuda`, `rocm`, or `auto` for whichever the host has). `rdma` passes its verbs
    devices with locked memory. `pid_host` shares the host's process namespace, so a diagnostic can
    name the process that holds a port.
    """

    image: str
    remote_dir: str
    paths: tuple[str, ...] = ()
    writable: tuple[str, ...] = ()
    events: bool = False
    gpus: str | None = None
    rdma: bool = False
    pid_host: bool = False
    # Environment names passed from the starting process, without their values.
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
    """Return shell text that checks the host and sets the `docker run` options of `container`.

    The options become the positional parameters, and `$root` is the deployment directory's absolute
    path. `home` is the SSH user's home, `$HOME` by default. Every bind has the same path inside as
    on the host. A read-only path the host lacks is left out, so the step's own check names it.
    """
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
        # The host's /dev device number, which the image's entry point checks the bind against
        # where the host's /dev is no devtmpfs. Every coreutils release prints `%d`.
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
    """Return a host script that runs `script` in a container of the host image.

    The script exits with the container's status, runs from the user's home and passes its standard
    input on. A signal that stops the host script, such as its time limit or an interrupt's stop,
    removes the container, which would otherwise outlive its `docker run` client. The script then
    ignores further signals, as `timeout` passes the stop's signal on to the process group again.
    """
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
    """Return host shell text that starts `argv` in a detached container `name` of the host image.

    The container starts in the deployment directory, after any earlier container of that name is
    removed.
    """
    if not re.fullmatch(r"narwhal-[a-z0-9][a-z0-9_.-]*", name):
        raise ValueError(f"container name {name!r} must start with narwhal-")
    return (
        options(container)
        + f"docker rm --force {name} > /dev/null 2>&1 || true\n"
        + f'docker run --detach --pull never --name {name} -w "$root" "$@" {container.image} '
        + shlex.join(argv)
        + " > /dev/null\n"
    )


def supervised_argv(
    container: Container,
    name: str,
    run_id: str,
    argv: Sequence[str],
    home: str,
    environment_file: str,
    stop_timeout_s: int,
) -> tuple[str, ...]:
    """Return the host command that runs `argv` as the supervised container `name`.

    The container is detached, starts in the deployment directory, restarts under Docker's
    `on-failure` policy, and runs with `--init` so a stop's SIGTERM reaches `argv`. It reads its
    environment from `environment_file`, so no value appears in an argument list. A container of the
    name stops and is removed first, as the name carries the run ID. The command prints the new
    container's ID.
    """
    from .supervision import RUN_LABEL

    script = (
        f"fail() {{ printf '{HOST_CAUSE}%s\\n' \"$1\" >&2; exit 4; }}\n"
        + options(container, home=home)
        + f"docker stop {name} > /dev/null 2>&1 || true\n"
        + f"docker rm --force {name} > /dev/null 2>&1 || true\n"
        + "exec docker run --detach --init --pull never --restart on-failure "
        + f"--stop-timeout {int(stop_timeout_s)} --name {name} "
        + f"--label {RUN_LABEL}={run_id} --env-file {shlex.quote(environment_file)} "
        + f'-w "$root" "$@" {container.image} {shlex.join(argv)}'
    )
    return ("/bin/sh", "-c", script, "sh")


def shell_script(container: Container, role: str) -> str:
    """Return a host command that opens an interactive shell in the host image.

    The shell starts in the deployment directory with `role`'s environment loaded.
    """
    inner = f"set +x; . ./runs/deployment/.env.{role} && exec bash --noprofile --norc -i"
    return (
        f"fail() {{ printf '{HOST_CAUSE}%s\\n' \"$1\" >&2; exit 4; }}\n"
        + options(container)
        + f'exec docker run --rm -it --pull never -w "$root" "$@" {container.image} '
        + f"sh -c {shlex.quote(inner)}"
    )


def prelude(remote_dir: str, role: str | None = None) -> str:
    """Start a host script in the deployment directory, with `role`'s environment loaded."""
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
. ./runs/deployment/.env.{role}
"""
    return script


def _gunzip(data: bytes) -> bytes:
    """Return `data` decompressed, refusing more than FILE_GZ_LIMIT or data after its stream."""
    inflater = zlib.decompressobj(wbits=31)
    found = inflater.decompress(data, FILE_GZ_LIMIT + 1)
    if len(found) > FILE_GZ_LIMIT or inflater.unconsumed_tail:
        raise ValueError("it expands past the limit")
    if not inflater.eof or inflater.unused_data:
        raise ValueError("its gzip stream is incomplete or followed by more data")
    return found


def files(output: str) -> dict[str, bytes]:
    """Return the files a step returned, by path relative to the attempt directory.

    They come from the FILE lines and the gzip-compressed FILE_GZ lines of `output`.
    """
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
    """Write returned files under `directory`, each new and private."""
    for name, data in sorted(returned.items()):
        path = directory / name
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private(path, data)


@dataclass(frozen=True)
class Step:
    """One command on one host, in a fresh working directory of the deployment directory.

    `workdir` is created first, and must not exist yet. `command` is shell text, so quote its
    arguments with `shlex`. `returns` maps each name in the attempt directory to a path on the host,
    a directory's files included, returned whether the command passed or not. `container` runs the
    whole step in the host image. Without it the step runs on the host.
    """

    host: Host
    stage: str
    operation: str
    remote_dir: str
    role: str | None
    command: str
    workdir: str | None = None
    returns: Mapping[str, str] | None = None
    # Shell text run after a failed command, before the files return, such as a cleanup.
    on_failure: str = ""
    container: Container | None = None


def run(ssh: SSH, step: Step, directory: Path) -> str:
    """Run `step`, write the files it returns to `directory`, and return its output.

    Raises `StepFailed` with the command's last error line, or its last output line when it
    wrote no error, after writing the files. The output returned is standard output.
    """
    script = prelude(step.remote_dir, step.role)
    if step.workdir is not None:
        workdir = PurePosixPath(step.workdir)
        script += (
            f"mkdir -p {shlex.quote(str(workdir.parent))}\nmkdir {shlex.quote(str(workdir))}\n"
        )
    # Standard error is kept apart: a command's cause is its last error line, which a
    # block-buffered standard output can print after.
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
    """Copy `source` to `target` on `host`, a new file checked against the source's SHA-256."""
    expected = hashlib.sha256(source.read_bytes()).hexdigest()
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
    """Copy `source` over `target` on `host`, checked against its SHA-256.

    The file is renamed into place, so a reader sees the old file or the new one.
    """
    expected = hashlib.sha256(source.read_bytes()).hexdigest()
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
    """A supervision `Runner` that runs each command on `host` over `ssh`.

    The command's exit status, output and error output come back as they would locally, and
    a missing executable exits 127, as it does under a shell.
    """

    def __init__(self, ssh: SSH, host: Host, stage: str) -> None:
        self.ssh = ssh
        self.host = host
        self.stage = stage

    def __call__(
        self, argv: Sequence[str], *, input: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        command = shlex.join(argv)
        # The input, such as a unit's environment with its credentials, reaches the command on
        # standard input through ssh, so neither the host log nor an argument list holds it.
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
    """An SSH runner whose scripts run in the host image on each host.

    `containers` gives the container of each host. Scripts keep their standard input, so a
    step that reads it, such as a clock exchange, works as it does on the host. `sample`
    runs a fabric sample's server in a detached container on the destination host, which
    outlives the session that started it, and its client in the image on the source host.
    """

    def __init__(self, ssh: SSH, containers: Callable[[Host], Container]) -> None:
        self.ssh = ssh
        self.containers = containers

    def log(self, host: Host) -> Path:
        return self.ssh.log(host)

    def cancel(self) -> None:
        """Stop the host commands in flight, as `SSH.cancel` does."""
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
        wrapped = in_image(self.containers(host), script)
        if feed is None:
            return self.ssh.run(host, stage, operation, wrapped, payload=payload, reason=reason)
        return self.ssh.run(
            host, stage, operation, wrapped, payload=payload, reason=reason, feed=feed
        )

    def sample(self, plan: Any, where: str, sample: Any) -> bytes:
        """Run one fabric sample: the server on the destination, the client on the source."""
        from . import fabric

        for host in (sample.source.host, sample.destination.host):
            fabric._listeners(plan, self, where, host)  # type: ignore[arg-type]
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
            # A start that fails or runs out of time may already have left a server running.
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
