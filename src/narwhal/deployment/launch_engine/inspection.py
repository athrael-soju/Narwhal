"""Inspection of an engine host before launch preparation."""

from __future__ import annotations

import errno
import ipaddress
import json
import os
import re
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from narwhal.files import digest

from ...runtime.listeners import check_engine_bind, check_http_bind
from ..pipeline import stages
from .accelerators import gpu_inventory
from .backend import engine_backend, plan_launcher
from .docker import docker
from .evidence import CheckFailed, write_json
from .plan import build, verify_model

SCHEMA = "narwhal.host-inspection"
EVIDENCE = "host-inspection.json"
LOG = "inspection.log"
OWNER = "docker-owner.json"
ALLOCATION = (
    "role",
    "accelerator",
    "gpu_ids",
    "tensor_parallel_size",
    "accelerator_devices",
    "network_mode",
    "transfer",
    "environment",
)
CREDENTIALS = (
    "import json, os; print(json.dumps({'uid': os.getuid(), 'gid': os.getgid(), "
    "'groups': sorted(set(os.getgroups())), "
    "'uid_map': open('/proc/self/uid_map').read(), "
    "'gid_map': open('/proc/self/gid_map').read()}))"
)
ACL = "system.posix_acl_access"
NETWORK_DEVICES = Path("/sys/class/net")
UCX_YES = {"y", "yes", "on", "1"}


class Inputs(NamedTuple):
    """Launch record, plan and environment of one host inspection."""

    source: Path
    record: dict
    plan: dict
    values: dict[str, str]
    env: Mapping[str, str]
    backend: str

    @property
    def node(self) -> str:
        """Node number of the engine role."""
        return str(self.record["role"]).removeprefix("engine-")


def load_inputs(env: Mapping[str, str], backend: str, out: Path) -> Inputs:
    """Inspection inputs read from the launch record and the environment."""
    source = Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"])
    record = json.loads(source.read_text())
    if not isinstance(record, dict):
        raise ValueError(f"{source}: expected a JSON object")
    plan, values = build(record, dict(env), out, backend=backend)
    inputs = Inputs(source, record, plan, values, env, backend)
    for name in ("NARWHAL_FABRIC_INTERFACE", f"NARWHAL_NODE_{inputs.node}_IP", "NARWHAL_RUN_DIR"):
        if not env.get(name):
            raise KeyError(name)
    ipaddress.ip_address(env[f"NARWHAL_NODE_{inputs.node}_IP"])
    attestation_address(env, inputs.node)
    return inputs


def attestation_address(env: Mapping[str, str], node: str) -> tuple[str, int]:
    """Host and port of the attestation URL of a node."""
    name = f"NARWHAL_NODE_{node}_ATTESTATION_URL"
    url = env.get(name)
    if not url:
        raise KeyError(name)
    attestation = urlsplit(url)
    host, port = attestation.hostname, attestation.port
    if attestation.scheme != "http" or host is None or port is None:
        raise ValueError(f"{name} {url!r} names no HTTP host and port")
    return host, port


def can_read_write(info: os.stat_result, uid: int, gid: int, groups: list[int]) -> bool:
    """Whether the mode bits of a file let a user read and write it."""
    if uid == 0:
        return True
    mode = info.st_mode
    if info.st_uid == uid:
        return mode & 0o600 == 0o600
    if info.st_gid == gid or info.st_gid in groups:
        return mode & 0o060 == 0o060
    return mode & 0o006 == 0o006


def has_acl(path: str) -> bool:
    """Whether a path carries a POSIX access control list."""
    try:
        os.getxattr(path, ACL)
    except OSError as error:
        if error.errno in {errno.ENODATA, errno.ENOTSUP, errno.EOPNOTSUPP}:
            return False
        raise
    return True


def _mapping(text: str) -> list[list[str]]:
    return [line.split() for line in text.splitlines()]


def same_ids(credentials: Mapping[str, object]) -> list[str]:
    """Problems of an engine user whose ID maps differ from those of this process."""
    problems = []
    for name in ("uid_map", "gid_map"):
        mapping = credentials.get(name)
        own = Path("/proc/self", name).read_text()
        if not isinstance(mapping, str):
            problems.append(f"the engine user's {name} is unknown")
        elif _mapping(mapping) != _mapping(own):
            ranges = "; ".join(" ".join(line) for line in _mapping(mapping))
            problems.append(
                f"the engine user runs in another user namespace ({name} {ranges!r}), so its IDs "
                "are not the IDs that the device owners name"
            )
    return problems


def inspect(out: Path, inputs: Inputs) -> dict:
    """Inspect the host, write host-inspection.json and return the report."""
    return _Inspection(out, inputs).run()


class _Inspection:
    """One host inspection with its report and failures."""

    def __init__(self, out: Path, inputs: Inputs) -> None:
        self.out = out
        self.inputs = inputs
        self.record = inputs.record
        self.report: dict = {}
        self.failures: list[str] = []
        self.image_id: str | None = None
        self.user: dict | None = None
        self.gpu_devices: list[str] = []

    def run(self) -> dict:
        """Run every check, write the report and raise when a check failed."""
        container = self.inputs.backend == "container"
        checks: list[tuple[str, Callable[[dict], None]]] = [("accelerators", self.accelerators)]
        if container:
            checks.append(("image", self.image))
        checks += [
            ("engine_user", self.engine_user),
            ("model", self.model),
            ("run_directory", self.run_directory),
            ("fabric_interface", self.fabric_interface),
            ("ports", self.ports),
            ("devices", self.devices),
        ]
        for name, check in checks:
            self.check(name, check)
        document = {
            "schema": SCHEMA,
            "schema_version": 1,
            "role": self.record["role"],
            "backend": self.inputs.backend,
            "launch_config": str(self.inputs.source),
            "launch_config_sha256": digest(self.inputs.source),
            "allocation": {field: self.record.get(field) for field in ALLOCATION},
            **self.report,
            "failures": self.failures,
            "passed": not self.failures,
        }
        path = self.out / EVIDENCE
        write_json(path, document)
        if self.failures:
            raise CheckFailed(f"{'; '.join(self.failures)}; inspect {path}")
        return document

    def check(self, name: str, function: Callable[[dict], None]) -> None:
        """Run one check and record its observations and its failure."""
        observed: dict = {}
        self.report[name] = observed
        try:
            function(observed)
        except stages.StageTimeout:
            raise
        except (CheckFailed, OSError, ValueError, RuntimeError, KeyError) as error:
            detail = f"{error.args[0]} is unset" if isinstance(error, KeyError) else str(error)
            self.failures.append(f"{name}: {detail}")

    def command(self, args: list[str]) -> str:
        """Output of a command recorded in the inspection log."""
        log = self.out / LOG
        result = stages.run(args, stage="engine-inspect", log=log)
        if result.returncode:
            raise RuntimeError(f"{args[0]} exited {result.returncode}; inspect {log}")
        return result.stdout

    def accelerators(self, observed: dict) -> None:
        """Check the GPUs of the host against the GPUs selected by the launch record."""
        runtime, gpus, common = gpu_inventory(self.command)
        observed.update(runtime=runtime, gpus=gpus, common_devices=common)
        visibility = self.record["gpu_visibility_env"]
        expected = "rocm" if visibility == "ROCR_VISIBLE_DEVICES" else "cuda"
        problems = []
        if runtime != expected:
            problems.append(f"the host's GPUs run {runtime}, but {visibility} selects {expected}")
        selected = []
        for name in self.record["gpu_ids"]:
            matches = [gpu for gpu in gpus if name in (gpu["id"], gpu.get("uuid"))]
            if matches:
                selected.append(matches[0])
            else:
                problems.append(f"gpu_ids names {name}, which is no GPU index or UUID on this host")
        ids = [gpu["id"] for gpu in selected]
        observed["selected"] = ids
        if len(set(ids)) != len(ids):
            problems.append("gpu_ids names one GPU twice")
        declared = self.record["accelerator"]
        problems += [
            f"GPU {gpu['id']} is {gpu['name']!r}, not the declared accelerator {declared!r}"
            for gpu in selected
            if gpu["name"] != declared
        ]
        required = [("the KFD", "/dev/kfd")] if runtime == "rocm" else []
        required += [(f"GPU {gpu['id']}", gpu["device"]) for gpu in selected]
        self.gpu_devices = list(dict.fromkeys([*common, *(device for _, device in required)]))
        if self.inputs.backend == "container":
            for owner, device in required:
                if device not in self.record["accelerator_devices"]:
                    problems.append(f"accelerator_devices lacks {device} for {owner}")
        if problems:
            raise CheckFailed("; ".join(problems))

    def image(self, observed: dict) -> None:
        """Check that the local engine image is the configured one."""
        image = self.inputs.env["NARWHAL_ENGINE_IMAGE"]
        inspection = json.loads(docker(["image", "inspect", image], self.out, LOG))[0]
        digests = inspection.get("RepoDigests") or []
        observed.update(
            configured=image,
            id=inspection["Id"],
            repo_digests=digests,
            user=(inspection.get("Config") or {}).get("User") or "",
        )
        if image.startswith("sha256:"):
            if inspection["Id"] != image:
                raise CheckFailed(f"the local image ID is {inspection['Id']}, not {image}")
        elif image not in digests:
            raise CheckFailed(f"{image} is not among the local image's registry digests")
        self.image_id = inspection["Id"]

    def engine_user(self, observed: dict) -> None:
        """Record the user that the engine runs as and check its user namespace."""
        if self.inputs.backend == "container":
            if self.image_id is None:
                raise CheckFailed("the image check failed, so the image's user is unknown")
            output = docker(
                [
                    "run",
                    "--rm",
                    "--network",
                    "none",
                    "--entrypoint",
                    "python3",
                    self.image_id,
                    "-c",
                    CREDENTIALS,
                ],
                self.out,
                LOG,
            )
            lines = output.splitlines()
            credentials = json.loads(lines[-1]) if lines else None
            if not isinstance(credentials, dict):
                raise CheckFailed(f"the image's python3 printed no credentials; inspect {LOG}")
            observed["source"] = "image"
        else:
            credentials = {
                "uid": os.getuid(),
                "gid": os.getgid(),
                "groups": sorted(set(os.getgroups())),
                "uid_map": Path("/proc/self/uid_map").read_text(),
                "gid_map": Path("/proc/self/gid_map").read_text(),
            }
            observed["source"] = "process"
        user = {name: credentials[name] for name in ("uid", "gid", "groups")}
        observed.update(
            user, uid_map=credentials.get("uid_map"), gid_map=credentials.get("gid_map")
        )
        if type(user["uid"]) is not int or type(user["gid"]) is not int:
            raise CheckFailed("the engine user's credentials are not numeric IDs")
        if problems := same_ids(credentials):
            raise CheckFailed("; ".join(problems))
        self.user = user

    def model(self, observed: dict) -> None:
        """Check the model files against their pinned digests."""
        config = Path(self.inputs.env["NARWHAL_MODEL_DIR"]) / "config.json"
        observed["config_sha256"] = digest(config)
        files = verify_model(self.inputs.plan, self.inputs.env, self.inputs.backend)
        observed.update(directory_sha256=files.directory, tree_sha256=files.tree)
        if files.model_file is not None:
            observed.update(path=self.inputs.plan["model_path"], sha256=files.model_file)

    def run_directory(self, observed: dict) -> None:
        """Check that the run directory exists."""
        path = Path(self.inputs.env["NARWHAL_RUN_DIR"])
        observed["path"] = str(path)
        if not path.is_dir():
            raise CheckFailed(f"NARWHAL_RUN_DIR {path} is not a directory")

    def fabric_interface(self, observed: dict) -> None:
        """Check that the fabric interface is up and holds the address of the node."""
        name = self.inputs.env["NARWHAL_FABRIC_INTERFACE"]
        address = ipaddress.ip_address(self.inputs.env[f"NARWHAL_NODE_{self.inputs.node}_IP"])
        every = json.loads(self.command(["ip", "-json", "address", "show"]))
        interfaces = [entry for entry in every if entry.get("ifname") == name]
        if not interfaces:
            raise CheckFailed(f"{name} is not an interface on this host")
        flags = interfaces[0].get("flags", [])
        addresses = [
            entry["local"] for entry in interfaces[0].get("addr_info", []) if "local" in entry
        ]
        observed.update(
            name=name,
            flags=flags,
            operstate=interfaces[0].get("operstate"),
            addresses=addresses,
            fabric_address=str(address),
        )
        problems = []
        if "UP" not in flags:
            problems.append(f"{name} is down")
        if str(address) not in {str(ipaddress.ip_address(local)) for local in addresses}:
            problems.append(f"{name} does not hold NARWHAL_NODE_{self.inputs.node}_IP {address}")
        if self.record["transfer"]["transport"] == "ucx_tcp":
            problems += self.ucx_tcp_devices(observed, every)
        if problems:
            raise CheckFailed("; ".join(problems))

    def ucx_tcp_devices(self, observed: dict, interfaces: list[dict]) -> list[str]:
        """Problems of bridge devices named for UCX TCP transfer."""
        values = self.inputs.values
        if values.get("UCX_TCP_BRIDGE_ENABLE", "n").lower() in UCX_YES:
            return []
        named = [d for d in values.get("UCX_NET_DEVICES", "").split(",") if d.strip()]
        bridges = [d for d in named if (NETWORK_DEVICES / d / "bridge").is_dir()]
        offered = [
            str(entry["ifname"])
            for entry in interfaces
            if {"UP", "LOWER_UP"} <= set(entry.get("flags", []))
            and any("local" in found for found in entry.get("addr_info", []))
            and not (NETWORK_DEVICES / str(entry["ifname"]) / "bridge").is_dir()
        ]
        observed["ucx_tcp_devices"] = offered
        return [
            f"UCX_NET_DEVICES names {device}, a bridge, which UCX does not list as a TCP device "
            f"unless UCX_TCP_BRIDGE_ENABLE is y; UCX offers {', '.join(offered) or 'none'}; set "
            "spec.engines.fabricInterface, or this engine's in spec.engines.nodes, to one of them"
            for device in bridges
        ]

    def ports(self, observed: dict) -> None:
        """Check that the engine, side channel, attestation and NCCL ports are free."""
        plan, node = self.inputs.plan, self.inputs.node
        fabric = engine_backend(plan.get("engine")).fabric
        endpoint = urlsplit(plan["endpoint"])
        host, port = endpoint.hostname, endpoint.port
        if host is None or port is None:
            raise CheckFailed(f"the engine URL {plan['endpoint']} names no host and port")
        if self.inputs.backend != "native":
            host = "::" if ":" in host else "0.0.0.0"
        engine = plan_launcher(plan)
        side_host, side_port = engine.side_channel_address(self.inputs.values)
        attest_host, attest_port = attestation_address(self.inputs.env, node)
        listeners: list[tuple[str, str, int, Callable[[], None]]] = [
            ("engine", host, port, lambda: fabric.check_engine_bind(host, port)),
            (
                engine.side_channel,
                side_host,
                side_port,
                lambda: fabric.check_engine_bind(side_host, side_port, fabric=True),
            ),
            (
                "attestation",
                attest_host,
                attest_port,
                lambda: check_http_bind(attest_host, attest_port),
            ),
        ]
        if (nccl := plan.get("nccl_port")) is not None:
            listeners.append(("NCCL", host, nccl, lambda: fabric.check_engine_bind(host, nccl)))
        problems = []
        observed["listeners"] = []
        for label, address, number, bind in listeners:
            try:
                bind()
            except OSError as error:
                problems.append(f"the {label} port {number} at {address} is unavailable: {error}")
                free = False
            else:
                free = True
            observed["listeners"].append(
                {"name": label, "host": address, "port": number, "free": free}
            )
        if self.record["transfer"]["transport"] == "ucx_tcp":
            problems += self.ucx_ports(observed)
        if problems:
            raise CheckFailed("; ".join(problems))

    def ucx_ports(self, observed: dict) -> list[str]:
        """Problems of the UCX TCP port range, such as too few free ports."""
        value = self.inputs.values["UCX_TCP_PORT_RANGE"]
        source = self.inputs.env[f"NARWHAL_NODE_{self.inputs.node}_IP"]
        bounds = re.fullmatch(r"([0-9]{1,5})-([0-9]{1,5})", value)
        if bounds is None or not 1 <= int(bounds[1]) <= int(bounds[2]) <= 65535:
            return [f"NARWHAL_UCX_TCP_PORT_RANGE {value!r} is not a port range LOW-HIGH"]
        devices = [d for d in str(self.record["transfer"]["net_devices"]).split(",") if d.strip()]
        needed = int(self.record["tensor_parallel_size"]) * max(1, len(devices))
        busy = []
        ports = range(int(bounds[1]), int(bounds[2]) + 1)
        for port in ports:
            try:
                check_engine_bind(source, port)
            except OSError:
                busy.append(port)
        free = len(ports) - len(busy)
        observed["ucx_tcp_port_range"] = {
            "range": value,
            "host": source,
            "listeners": needed,
            "free": free,
            "unavailable": busy,
        }
        if free < needed:
            listed = ", ".join(map(str, busy[:10])) + (", ..." if len(busy) > 10 else "")
            return [
                f"NARWHAL_UCX_TCP_PORT_RANGE {value} at {source} has {free} free ports and the "
                f"engine opens {needed} UCX listeners; unavailable: {listed}"
            ]
        return []

    def devices(self, observed: dict) -> None:
        """Check that the engine user can read and write each planned device."""
        planned = [*self.record["accelerator_devices"], *self.record["transfer"]["devices"]]
        paths = list(dict.fromkeys([*planned, *self.gpu_devices]))
        problems = []
        if self.user is None:
            problems.append("the engine user is unknown, so no device permission was checked")
        observed["devices"] = []
        for path in paths:
            try:
                info = os.stat(path)
            except FileNotFoundError:
                problems.append(f"{path} is missing")
                observed["devices"].append({"path": path, "present": False})
                continue
            row: dict = {
                "path": path,
                "present": True,
                "character_device": stat.S_ISCHR(info.st_mode),
                "mode": f"{stat.S_IMODE(info.st_mode):04o}",
                "uid": info.st_uid,
                "gid": info.st_gid,
            }
            if row["character_device"]:
                row.update(major=os.major(info.st_rdev), minor=os.minor(info.st_rdev))
            else:
                problems.append(f"{path} is not a character device")
            row["acl"] = has_acl(path)
            if row["acl"]:
                problems.append(
                    f"{path} carries an access control list, which replaces its group bits with "
                    "the list's mask; remove the list and grant the engine user access through "
                    "the owner, group or other bits"
                )
            elif self.user is not None:
                user = self.user
                row["read_write"] = can_read_write(info, user["uid"], user["gid"], user["groups"])
                if not row["read_write"]:
                    problems.append(
                        f"{path} (mode {row['mode']}, owner {info.st_uid}:{info.st_gid}) is not "
                        f"readable and writable by the engine user {user['uid']}:{user['gid']}"
                    )
            observed["devices"].append(row)
        if problems:
            raise CheckFailed("; ".join(problems))
