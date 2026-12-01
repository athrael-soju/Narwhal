"""Run the steps of a Kubernetes engine pod with the Python of the unmodified engine image.

The launch delivers this module to the pod in a ConfigMap, with checkpoint.py, verdict.py and
the backend's probe reader (as probe_reader.py). All import only the standard library. The
bootstrap checks each against its SHA-256, then runs this module in isolated mode. Each step
takes its arguments after its name:

- `checkpoint <sidecar user>` gives the pod's directory to the sidecar's user and records the
  tree digest of the model files the pod serves.
- `runtime-check <seconds> <probe arguments>` runs the probe in that budget and records its verdict.
- `serve <credential variables> <engine arguments>` judges the records again, then replaces
  itself with the engine. It redacts each comma-separated credential variable from the output.

The records go to the pod's own directory, which the sidecar serves to the engine-check Job.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

# The pod's paths below lie under the directory that holds the pod-step directory: / in the
# pod, and a directory of its own when a test runs the steps.
ROOT = Path(__file__).parent.parent
HOOKS = Path("/narwhal-hooks")
TOOLS = Path("/narwhal-pod")
STATE = Path("/narwhal-state")
MODEL = Path("/model")
# The volume the engine container shares with its attestation sidecar.
ENGINE = Path("/narwhal-engine")
PROC = Path("/proc")
VERBS_DEVICES = Path("/dev/infiniband")
VERBS_CLASS = Path("/sys/class/infiniband_verbs")
CHECKPOINT_RECORD = "checkpoint.json"
RUNTIME_RECORD = "runtime-check.json"
# An engine process's directory in the engine volume holds the outputs of the backend's
# inspections, the engine's output, and the KV cache layout the cache capture hook writes.
INSPECTIONS_RECORD = "inspections.json"
STARTUP_LOG = "startup.log"
# The engine's output the startup log keeps: its start, which the attestation reads. The rest
# reaches the container's output alone, which the kubelet rotates.
STARTUP_LOG_BYTES = 16 * 1024 * 1024
# The line that ends a startup log that reached STARTUP_LOG_BYTES.
STARTUP_LOG_FULL = b"[narwhal: the startup log ends here; the container's output holds the rest]\n"
CACHE_LAYOUT = "cache-layout.json"
# The backend's inspections, delivered with the pod steps when the backend has any.
INSPECTIONS_MODULE = "inspections"
# The pod specification sets both from the downward API.
POD_UID_ENV = "NARWHAL_POD_UID"
NODE_NAME_ENV = "NARWHAL_NODE_NAME"


class StepFailure(Exception):
    """A pod step that cannot pass. The message names the cause."""


def local(path: Path) -> Path:
    """Return where this process reads the pod path `path`. Records keep the pod path."""
    return ROOT / path.relative_to("/")


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def delivered_files() -> dict[str, dict[str, str]]:
    """Return the SHA-256 of each delivered file, by mount path and file name.

    The kubelet's own entries in a ConfigMap volume start with two dots.
    """
    return {
        str(root): {
            name: file_digest(local(root) / name)
            for name in sorted(os.listdir(local(root)))
            if not name.startswith("..")
        }
        for root in (HOOKS, TOOLS)
    }


def launch_plan() -> tuple[dict, str]:
    path = local(HOOKS) / "launch.json"
    return json.loads(path.read_text()), file_digest(path)


def record_header(plan_sha256: str) -> dict:
    return {
        "plan_sha256": plan_sha256,
        "pod_uid": os.environ[POD_UID_ENV],
        "node": os.environ[NODE_NAME_ENV],
        "files": delivered_files(),
    }


def write_record(name: str, record: dict) -> None:
    # A restarted pod sandbox runs its init containers again. The latest record replaces the
    # earlier one, and `narwhal-engine check` keeps each copy it reads.
    pending = local(STATE) / f".{name}.{os.getpid()}"
    pending.write_text(json.dumps(record, indent=2) + "\n")
    os.replace(pending, local(STATE) / name)


def network_device(plan: dict) -> dict:
    """Return the network interface the plan names as the KV device of a ucx_tcp engine."""
    return {
        "verbs_device": None,
        "hca": None,
        "port": None,
        "ucx_net_devices": plan["kubernetes"]["net_devices"],
    }


def transfer_device(plan: dict) -> dict:
    """Return the HCA the RDMA device plugin allocated to this container, at the plan's port.

    For a ucx_tcp plan, which holds no HCA, return its network interface. The container sends KV
    through no HCA but the one the plan names, so the fleet's RDMA resource must hold that HCA
    alone on the node.
    """
    if plan["kubernetes"]["hca"] is None:
        return network_device(plan)
    names = sorted(path.name for path in local(VERBS_DEVICES).glob("uverbs*"))
    if len(names) != 1:
        raise StepFailure(
            f"the container holds {len(names)} RDMA verbs devices under {VERBS_DEVICES}; "
            "the engine needs exactly one"
        )
    try:
        hca = (local(VERBS_CLASS) / names[0] / "ibdev").read_text().strip()
    except OSError as error:
        raise StepFailure(f"the HCA of {names[0]} is unreadable: {error}") from error
    if not hca:
        raise StepFailure(f"{VERBS_CLASS / names[0] / 'ibdev'} names no HCA")
    planned = plan["kubernetes"]["hca"]
    if hca != planned:
        raise StepFailure(
            f"the RDMA device plugin allocated HCA {hca} to this container, and "
            f"transfer.net_devices names {planned}, the HCA the fabric stages measure; give the "
            f"fleet an RDMA resource that holds only {planned} on this node"
        )
    port = plan["kubernetes"]["hca_port"]
    return {"verbs_device": names[0], "hca": hca, "port": port, "ucx_net_devices": f"{hca}:{port}"}


def delivered_module(name: str) -> ModuleType:
    """Load a module of the pod-step directory."""
    path = local(TOOLS) / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"narwhal_pod_{name}", path)
    if spec is None or spec.loader is None:
        raise StepFailure(f"{path} is not a Python module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def probe_environment(device: dict) -> dict[str, str]:
    """Return the environment the probe runs with: the container's, with the allocated HCA."""
    return {**os.environ, "UCX_NET_DEVICES": device["ucx_net_devices"]}


def judge(plan: dict, device: dict, output: str) -> dict:
    """Return the verdict on probe output, as `narwhal-engine check` gives it.

    Raise ValueError for output that fails.
    """
    return delivered_module("verdict").verdict(
        delivered_module("probe_reader"), plan, probe_environment(device), output
    )


def fail(message: str) -> int:
    print(f"narwhal: {message}", file=sys.stderr)
    return 1


def hand_over(user: int) -> None:
    """Give the pod's own directory to the sidecar's user.

    The directory keeps its group, root's as the kubelet makes it, and lets that group write.
    """
    directory = local(STATE)
    os.chown(directory, user, -1)
    directory.chmod(0o775)


def checkpoint(user: int) -> int:
    hand_over(user)
    plan, plan_sha256 = launch_plan()
    header = record_header(plan_sha256)
    try:
        manifest = delivered_module("checkpoint").inspect_checkpoint(local(MODEL), contained=True)
    except (OSError, ValueError, StepFailure) as error:
        message = f"checkpoint inspection failed: {error}"
        write_record(CHECKPOINT_RECORD, {**header, "error": message})
        return fail(message)
    write_record(
        CHECKPOINT_RECORD,
        {
            **header,
            "model_tree_sha256": manifest["model_tree_sha256"],
            # The attestation sidecar compares the files' status with it, reading no file.
            "status_sha256": manifest["status_sha256"],
            "file_count": manifest["file_count"],
            "bytes_verified": manifest["bytes_verified"],
        },
    )
    if manifest["model_tree_sha256"] != plan["model_tree_sha256"]:
        return fail(f"the model files under {MODEL} differ from the launch plan's tree digest")
    return 0


def runtime_check(seconds: float, probe: list[str]) -> int:
    plan, plan_sha256 = launch_plan()
    header = record_header(plan_sha256)
    try:
        device = transfer_device(plan)
    except StepFailure as error:
        write_record(RUNTIME_RECORD, {**header, "error": str(error)})
        return fail(str(error))
    try:
        result = subprocess.run(
            [sys.executable, *probe],
            env=probe_environment(device),
            capture_output=True,
            text=True,
            timeout=seconds,
        )
    except subprocess.TimeoutExpired as error:
        message = f"the runtime check exceeded {seconds:g} seconds"
        write_record(
            RUNTIME_RECORD,
            {
                **header,
                "transfer_device": device,
                "error": message,
                "stdout": _text(error.stdout),
                "stderr": _text(error.stderr),
            },
        )
        return fail(message)
    record = {
        **header,
        "transfer_device": device,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    if result.returncode:
        write_record(RUNTIME_RECORD, record)
        return fail(f"the runtime check exited {result.returncode}")
    try:
        judged = judge(plan, device, result.stdout)
    except ValueError as error:
        write_record(RUNTIME_RECORD, {**record, "error": str(error)})
        return fail(str(error))
    write_record(RUNTIME_RECORD, {**record, "verdict": judged})
    return 0


def _text(output: str | bytes | None) -> str:
    if isinstance(output, bytes):
        return output.decode(errors="replace")
    return output or ""


def passed_records(plan: dict, plan_sha256: str) -> dict:
    """Return the runtime record once both records pass for this plan and this pod."""
    records = {}
    for name in (CHECKPOINT_RECORD, RUNTIME_RECORD):
        try:
            record = json.loads((local(STATE) / name).read_text())
        except (OSError, ValueError) as error:
            raise StepFailure(f"{STATE / name} is unreadable: {error}") from error
        if record.get("plan_sha256") != plan_sha256 or record.get("pod_uid") != os.environ.get(
            POD_UID_ENV
        ):
            raise StepFailure(f"{STATE / name} belongs to another launch plan or pod")
        if "error" in record:
            raise StepFailure(f"{STATE / name} records a failure: {record['error']}")
        records[name] = record
    if records[CHECKPOINT_RECORD].get("model_tree_sha256") != plan["model_tree_sha256"]:
        raise StepFailure("the checked model files differ from the launch plan's tree digest")
    runtime = records[RUNTIME_RECORD]
    if (
        runtime.get("returncode") != 0
        or not isinstance(runtime.get("stdout"), str)
        or not isinstance(runtime.get("verdict"), dict)
    ):
        raise StepFailure("the runtime check did not pass")
    return runtime


def process_name() -> str:
    """Return this process's name in the engine volume: its process ID and start ticks.

    The pod shares one process namespace, so the sidecar sees the engine under the same ID.
    """
    stat = local(PROC / "self" / "stat").read_text()
    return f"{stat.split(' ', 1)[0]}-{stat.rsplit(')', 1)[1].split()[19]}"


def process_directory() -> Path:
    """Open this process's directory in the engine volume and remove the earlier directories.

    The engine's user writes the directory. The sidecar runs as its own user and reads it.
    """
    root = local(ENGINE)
    name = process_name()
    for entry in root.iterdir():
        if entry.name == name:
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    directory = root / name
    directory.mkdir(mode=0o755)
    return directory


def inspect(plan: dict, plan_sha256: str, device: dict, directory: Path) -> None:
    """Run the backend's inspections in this container, and record each one's output.

    The attestation capture reads the record where a container capture runs each inspection
    in the live container through Docker.
    """
    if not (local(TOOLS) / f"{INSPECTIONS_MODULE}.py").exists():
        return
    commands = delivered_module(INSPECTIONS_MODULE).inspections(plan, plan_sha256)
    environment = {**probe_environment(device), "NARWHAL_CAPTURE_CACHE": "0"}
    seconds = plan["kubernetes"]["runtime_check_seconds"]
    records = {}
    for name, argv in sorted(commands.items()):
        try:
            result = subprocess.run(
                [sys.executable, *argv],
                env=environment,
                capture_output=True,
                text=True,
                timeout=seconds,
            )
        except subprocess.TimeoutExpired as error:
            records[name] = {
                "argv": argv,
                "error": f"the inspection exceeded {seconds:g} seconds",
                "stdout": _text(error.stdout),
                "stderr": _text(error.stderr),
            }
            continue
        records[name] = {
            "argv": argv,
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
    path = directory / INSPECTIONS_RECORD
    path.write_text(json.dumps(records, indent=2) + "\n")
    path.chmod(0o644)


# Copies its input to its output, and its first bytes to the file it names, which it creates.
# The file ends with the line it is given once it holds the number of bytes it is given.
# The serve step's first argument names the variables that can hold a credential in the
# engine container, comma-separated: the plan's engine launcher's API key variable and the
# routers' control token. The pod spec passes them, so the pod steps name no engine.
VARIABLE = re.compile(r"[A-Z_][A-Z0-9_]*")
# The copy replaces each credential, as its value and as Python and JSON quote it, wherever it
# appears. A chunk that ends in what could start one holds that tail until the next chunk.
TEE = """import json, os, sys
log = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
room, full = int(sys.argv[2]), sys.argv[3].encode()
values = [value for value in map(os.environ.get, sys.argv[4:]) if value]
forms = {form for value in values for form in (value, repr(value)[1:-1], json.dumps(value)[1:-1])}
secrets = sorted((form.encode() for form in forms), key=len, reverse=True)


def held(data):
    for size in range(min(max(map(len, secrets), default=1) - 1, len(data)), 0, -1):
        if any(secret.startswith(data[-size:]) for secret in secrets):
            return size
    return 0


def write(target, data):
    view = memoryview(data)
    while view:
        view = view[os.write(target, view):]


def emit(data):
    global log, room
    write(1, data)
    if log is None:
        return
    write(log, data[:room])
    room -= min(room, len(data))
    if not room:
        write(log, b"\\n" + full)
        os.close(log)
        log = None


pending = b""
while chunk := os.read(0, 65536):
    pending += chunk
    for secret in secrets:
        pending = pending.replace(secret, b"[REDACTED]")
    keep = held(pending)
    emit(pending[: len(pending) - keep])
    pending = pending[len(pending) - keep :]
emit(pending)
"""


def tee_command(path: Path, variables: Sequence[str]) -> list[str]:
    """Return the copy's command, which reads credential values from the inherited environment.

    The command names the credential variables, so its argument list holds no credential. The
    copy in `path` stops at STARTUP_LOG_BYTES.
    """
    full = STARTUP_LOG_FULL.decode()
    return [
        sys.executable,
        "-I",
        "-B",
        "-c",
        TEE,
        str(path),
        str(STARTUP_LOG_BYTES),
        full,
        *variables,
    ]


def tee(path: Path, variables: Sequence[str]) -> None:
    """Send the output of this process, then of the engine, to the container's output and `path`.

    Each credential the container holds is redacted. `path` keeps the first STARTUP_LOG_BYTES.
    """
    reader, writer = os.pipe()
    subprocess.Popen(tee_command(path, variables), stdin=reader)
    os.close(reader)
    for target in (1, 2):
        os.dup2(writer, target)
    os.close(writer)


def serve(variables: list[str], arguments: list[str]) -> int:
    if not all(VARIABLE.fullmatch(name) for name in variables):
        return fail("the credential variables must be environment variable names")
    plan, plan_sha256 = launch_plan()
    if arguments != plan["args"]:
        return fail("the engine arguments differ from the launch plan")
    try:
        checked = passed_records(plan, plan_sha256)
        device = transfer_device(plan)
    except StepFailure as error:
        return fail(str(error))
    if device != checked.get("transfer_device"):
        return fail("the allocated HCA differs from the HCA the runtime check recorded")
    # The kubelet restarts this container without its init containers. Each start judges the
    # recorded probe output again and does not trust the recorded verdict.
    try:
        judged = judge(plan, device, checked["stdout"])
    except ValueError as error:
        return fail(f"the recorded runtime check output fails: {error}")
    if judged != checked["verdict"]:
        return fail("the recorded verdict differs from the recorded runtime check output")
    directory = process_directory()
    inspect(plan, plan_sha256, device, directory)
    os.environ["UCX_NET_DEVICES"] = device["ucx_net_devices"]
    if "cache_capture_sha256" in plan:
        # The cache capture hook records the KV cache layout, as a container start enables it.
        os.environ.update(
            NARWHAL_CAPTURE_CACHE="1",
            NARWHAL_CACHE_PLAN=str(HOOKS / "launch.json"),
            NARWHAL_CACHE_OUTPUT=str(ENGINE / directory.name / CACHE_LAYOUT),
        )
    sys.stdout.flush()
    sys.stderr.flush()
    tee(directory / STARTUP_LOG, variables)
    # The engine keeps this process, so its process ID is the one the container started.
    os.execv(sys.executable, ["python3", *arguments])


def main(argv: list[str]) -> int:
    if argv[:1] == ["checkpoint"] and len(argv) == 2 and argv[1].isdigit():
        return checkpoint(int(argv[1]))
    if argv[:1] == ["runtime-check"] and len(argv) > 2:
        return runtime_check(float(argv[1]), argv[2:])
    if argv[:1] == ["serve"] and len(argv) > 2:
        return serve(argv[1].split(","), argv[2:])
    return fail(
        "usage: pod.py checkpoint <user> | runtime-check <seconds> <probe> | "
        "serve <credential variables> <engine>"
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
