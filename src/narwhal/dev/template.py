"""Dev templates and the instance files written from a template for a workstation fleet."""

from __future__ import annotations

import copy
import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from decimal import ROUND_CEILING, Decimal
from importlib import metadata, resources
from pathlib import Path
from typing import Any

from narwhal import provenance
from narwhal.config.loading import load as load_fleet
from narwhal.deployment.launch_engine.backend import launcher
from narwhal.deployment.launch_engine.start import gpu_memory
from narwhal.deployment.provision.engine_launch import selected_launch
from narwhal.files import digest, write_private
from narwhal.runtime.listeners import check_engine_bind

_PORT_RANGE_OFFSETS = {"engine_first": 1, "attestation_first": 101, "side_channel_first": 201}
# Distance from an engine's KV side-channel port to its NCCL port, for a backend that takes one.
NCCL_ABOVE_SIDE_CHANNEL = 100


def reference() -> dict:
    """Installed reference template."""
    return _read_template("reference-v1.json")


def default_template() -> dict:
    """Installed template used when none is given."""
    return _read_template("small-cuda-v1.json")


def _read_template(filename: str) -> dict:
    source = resources.files("narwhal.dev").joinpath(filename)
    document = json.loads(source.read_text())
    if document.get("schema") != "narwhal.dev-template" or document.get("schema_version") != 1:
        raise ValueError(f"installed Narwhal dev template {filename} requires schema version 1")
    return document


def _gpu_rows() -> list[dict[str, str]]:
    """Name and UUID of each GPU listed by nvidia-smi."""
    # WSL2 installs nvidia-smi under /usr/lib/wsl/lib.
    executable = shutil.which("nvidia-smi") or "/usr/lib/wsl/lib/nvidia-smi"
    try:
        result = subprocess.run(  # noqa: S603
            [executable, "--query-gpu=name,uuid", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ValueError(
            "NVIDIA GPU discovery failed; native template requires nvidia-smi"
        ) from exc
    rows = []
    for line in result.stdout.splitlines():
        fields = [field.strip() for field in line.split(",")]
        if len(fields) != 2 or not fields[0] or not fields[1].startswith("GPU-"):
            raise ValueError(f"NVIDIA GPU discovery returned an invalid row: {line!r}")
        rows.append({"name": fields[0], "uuid": fields[1]})
    if not rows:
        raise ValueError("NVIDIA GPU discovery found no GPUs")
    return rows


class _Ifaddrs(ctypes.Structure):
    """The `ifaddrs` structure filled by `getifaddrs` of libc."""

    pass


_Ifaddrs._fields_ = [
    ("ifa_next", ctypes.POINTER(_Ifaddrs)),
    ("ifa_name", ctypes.c_char_p),
    ("ifa_flags", ctypes.c_uint),
    ("ifa_addr", ctypes.c_void_p),
    ("ifa_netmask", ctypes.c_void_p),
    ("ifa_ifu", ctypes.c_void_p),
    ("ifa_data", ctypes.c_void_p),
]


def _ipv4_addresses(interface: str) -> list[str]:
    """IPv4 addresses of a network interface and its aliases."""
    libc = ctypes.CDLL(None, use_errno=True)
    name = os.fsencode(interface)
    head = ctypes.POINTER(_Ifaddrs)()
    if libc.getifaddrs(ctypes.byref(head)) != 0:
        raise OSError(ctypes.get_errno(), "getifaddrs failed")
    try:
        found = []
        node = head
        while node:
            entry = node.contents
            label = entry.ifa_name
            if entry.ifa_addr and label and (label == name or label.startswith(name + b":")):
                family = ctypes.c_ushort.from_address(entry.ifa_addr).value
                if family == socket.AF_INET:
                    # sockaddr_in holds the address after a 2-byte family and a 2-byte port.
                    raw = ctypes.string_at(entry.ifa_addr + 4, 4)
                    found.append(socket.inet_ntop(socket.AF_INET, raw))
            node = entry.ifa_next
        return found
    finally:
        libc.freeifaddrs(head)


def _address(interface: str) -> str:
    """The single IPv4 address of the fabric interface."""
    if not interface or not all(char.isalnum() or char in "_.-" for char in interface):
        raise ValueError("fabric interface must be a Linux network interface name")
    try:
        socket.if_nametoindex(interface)
        addresses = _ipv4_addresses(interface)
    except OSError as exc:
        names = ", ".join(sorted(name for _, name in socket.if_nameindex())) or "none"
        raise ValueError(
            f"fabric interface {interface!r} is unavailable; this host has: {names}"
        ) from exc
    if len(addresses) != 1:
        raise ValueError(f"select an interface with one IPv4 address: {interface}")
    return addresses[0]


def _check_packages(packages: dict[str, str]) -> None:
    for name, expected in packages.items():
        try:
            found = metadata.version(name)
        except metadata.PackageNotFoundError as exc:
            raise ValueError(f"native runtime requires installed {name}=={expected}") from exc
        if (found if "+" in expected else found.split("+", 1)[0]) != expected:
            raise ValueError(f"native runtime requires {name}=={expected}; found {found}")


def pinned_model_files(model: dict) -> dict[str, str]:
    """Pinned SHA-256 of each model file, keyed by its name in the model's directory."""
    if "filename" not in model:
        return dict(model["files_sha256"])
    files = {model["filename"]: model["sha256"]}
    if "mm_proj_filename" in model:
        files[model["mm_proj_filename"]] = model["mm_proj_sha256"]
    return files


def model_files(model: dict, model_path: Path) -> dict[Path, str]:
    """Pinned SHA-256 of each model file, keyed by path."""
    directory = model_path.parent if "filename" in model else model_path
    return {directory / name: expected for name, expected in pinned_model_files(model).items()}


def _port_layout(template: dict, count: int) -> tuple[dict[str, int], set[int]]:
    """Ports of the template, checked for range and collisions across the engines."""
    ports = template["ports"]
    if not 2 <= count <= 8:
        raise ValueError("Narwhal shared-device fleet requires 2 to 8 engines")
    used = {ports["router"]}
    if not 1 <= ports["router"] <= 65535:
        raise ValueError("router port is invalid")
    firsts = {key: ports[key] for key in _PORT_RANGE_OFFSETS}
    flag = launcher(template["runtime"].get("backend")).nccl_port_flag
    if flag is not None:
        if flag in template["runtime"].get("extra_args", []):
            raise ValueError(
                f"runtime.extra_args must not set {flag}, which would give every engine the "
                f"same port; each engine takes the NCCL port {NCCL_ABOVE_SIDE_CHANNEL} above its "
                "KV side-channel port"
            )
        side = ports["side_channel_first"]
        if type(side) is int:
            nccl = f"side_channel_first + {NCCL_ABOVE_SIDE_CHANNEL}"
            firsts[nccl] = side + NCCL_ABOVE_SIDE_CHANNEL
    for key, first in firsts.items():
        if type(first) is not int or not 1 <= first <= 65536 - count:
            raise ValueError(f"{key} cannot fit {count} engine ports")
        for port in range(first, first + count):
            if port in used:
                raise ValueError(f"template ports collide at {port}")
            used.add(port)
    return ports, used


def _check_free_ports(ports: set[int], address: str) -> None:
    for port in sorted(ports):
        try:
            check_engine_bind(address, port)
        except OSError as exc:
            raise ValueError(f"port {port} is unavailable on {address}") from exc


_FRACTIONS = ("gpu_memory_utilization", "device_allowance")
_MIB = ("engine_memory_mib", "device_memory_mib")


def _sized_in_mib(spec: dict) -> bool:
    """Whether the template sizes the engine memory in MiB."""
    return any(name in spec["allocation"] for name in _MIB)


def _fraction(mib: int, total_mib: int) -> float:
    """Share of the GPU memory that covers the MiB, rounded up to four decimals."""
    share = (Decimal(mib) / Decimal(total_mib)).quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
    return float(min(share, Decimal(1)))


def _check_budgets(allocation: dict, count: int) -> None:
    """Reject engine memory fractions that exceed the allowance of the GPU."""
    fraction = Decimal(str(allocation["gpu_memory_utilization"]))
    allowance = Decimal(str(allocation["device_allowance"]))
    if (
        not fraction.is_finite()
        or not allowance.is_finite()
        or not 0 < fraction <= 1
        or not fraction * count <= allowance <= 1
    ):
        raise ValueError("engine budgets exceed the shared GPU allowance")


def instance_gpus(value: dict) -> list[str]:
    """GPU UUIDs of an instance: one shared GPU, or one GPU for each engine."""
    return list(value["gpu_uuids"]) if "gpu_uuids" in value else [value["gpu_uuid"]]


def _select_gpus(
    rows: list[dict[str, str]], gpu_uuid: str | None, gpu_uuids: list[str] | None, count: int
) -> list[dict[str, str]]:
    """GPUs of the engines: the one shared GPU, or the listed GPU of each engine."""
    if gpu_uuids is None:
        selected = [row for row in rows if gpu_uuid is None or row["uuid"] == gpu_uuid]
        if len(selected) != 1:
            raise ValueError("select exactly one physical GPU with gpu_uuid")
        return selected
    found = {row["uuid"]: row for row in rows}
    missing = [uuid for uuid in gpu_uuids if uuid not in found]
    if missing:
        raise ValueError(f"nvidia-smi lists no GPU {', '.join(missing)}")
    selected = [found[uuid] for uuid in gpu_uuids[:count]]
    if len({row["name"] for row in selected}) != 1:
        raise ValueError("the engines' GPUs must be one product")
    return selected


def _check_gpu_list(gpu_uuids: list[str], count: int) -> None:
    repeated = sorted({uuid for uuid in gpu_uuids if gpu_uuids.count(uuid) > 1})
    if repeated:
        raise ValueError(f"--gpus names {', '.join(repeated)} more than once")
    if not all(uuid.startswith("GPU-") for uuid in gpu_uuids):
        raise ValueError("--gpus takes physical GPU UUIDs that start with GPU-")
    if count > len(gpu_uuids):
        raise ValueError(f"{count} engines need {count} GPUs; --gpus names {len(gpu_uuids)}")


def starts_directly(value: dict) -> bool:
    """Whether the template or instance starts its engines directly from a binary."""
    return value.get("start") == "direct"


def check_instance_ports(value: dict, root: Path) -> None:
    """Reject an instance that lacks a port range of launched engines."""
    ports = value.get("ports")
    missing = sorted(set(_PORT_RANGE_OFFSETS) - set(ports)) if isinstance(ports, dict) else []
    if missing:
        raise ValueError(
            f"instance {root} has no ports.{missing[0]}; prepare it again with narwhal deploy "
            "run --target local"
        )


def materialize(
    output: Path,
    *,
    model_dir: Path | None = None,
    model_path: Path | None = None,
    fabric_interface: str | None = None,
    gpu_uuid: str | None = None,
    gpu_uuids: list[str] | None = None,
    template: dict | None = None,
    engine_count: int | None = None,
    port_base: int | None = None,
    gpu_memory_utilization: float | None = None,
    device_allowance: float | None = None,
    engine_binary: Path | None = None,
    accelerated: bool | None = None,
    recorded: dict | None = None,
    engine_memory_mib: int | None = None,
    device_memory_mib: int | None = None,
) -> Path:
    """Check the host against the template and write the instance files of launched engines."""
    output = output.expanduser().resolve()
    if (output / "instance.json").exists():
        raise ValueError(f"{output} already holds an instance")
    if gpu_uuid is not None and gpu_uuids is not None:
        raise ValueError("select one shared GPU or a GPU per engine, not both")
    spec = copy.deepcopy(template if template is not None else default_template())
    if spec.get("schema") != "narwhal.dev-template" or spec.get("schema_version") != 1:
        raise ValueError("Narwhal dev template requires schema version 1")
    if starts_directly(spec):
        return _materialize_direct(
            output,
            spec,
            engine_binary=engine_binary,
            model_path=model_path,
            engine_count=engine_count,
            port_base=port_base,
            accelerated=accelerated,
            recorded=recorded,
            refused=(
                ("tokenizer directory", model_dir),
                ("GPU", gpu_uuid),
                ("GPUs", gpu_uuids),
                ("interface", fabric_interface),
                ("memory fractions", gpu_memory_utilization or device_allowance),
                ("memory in MiB", engine_memory_mib or device_memory_mib),
            ),
        )
    if engine_binary is not None or accelerated is not None:
        raise ValueError(
            "a template that launches its engines takes no engine binary or accelerator"
        )
    _apply_settings(
        spec,
        {
            "engine_count": engine_count,
            "gpu_memory_utilization": gpu_memory_utilization,
            "device_allowance": device_allowance,
            "engine_memory_mib": engine_memory_mib,
            "device_memory_mib": device_memory_mib,
        },
        port_base,
    )
    fabric_interface = fabric_interface if fabric_interface is not None else "eth0"
    model_dir, model_path, config_path = _check_model(spec["model"], model_dir, model_path)
    count = spec["allocation"]["engine_count"]
    ports, used_ports = _port_layout(spec, count)
    gpus = _allocate_gpus(spec, gpu_uuid, gpu_uuids, count)
    fraction = spec["allocation"]["gpu_memory_utilization"]
    allowance = spec["allocation"]["device_allowance"]
    ready = spec["runtime"].get("ready_seconds", 1)
    if type(ready) is not int or ready < 1:
        raise ValueError("runtime.ready_seconds must be a positive integer")
    engine = launcher(spec["runtime"].get("backend"))
    _check_packages(spec["runtime"]["expected_packages"])
    engine.check_dev_imports(spec["runtime"])
    engine.check_dev_files(spec["runtime"])
    address = _address(fabric_interface)
    _check_free_ports(used_ports, "127.0.0.1")
    shared = (
        {
            "group": f"{socket.gethostname()}:{gpus[0]['uuid']}",
            "gpu_uuid": gpus[0]["uuid"],
            "device_allowance": allowance,
            "gpu_memory_utilization": fraction,
        }
        if gpu_uuids is None
        else None
    )
    runtime = engine.dev_runtime(spec["runtime"], model_dir, fraction)
    engine.validate_runtime(runtime)
    launch, fleet = _documents(output, spec, runtime, gpus, shared, ports, count, fabric_interface)
    router_url = f"http://127.0.0.1:{ports['router']}"
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="narwhal-dev-check-") as temporary:
        trial = Path(temporary) / "fleet.json"
        trial.write_text(json.dumps(fleet))
        load_fleet(trial)
    output.mkdir(mode=0o700, exist_ok=True)
    instance = {
        "schema": "narwhal.dev-instance",
        "schema_version": 1,
        "backend": "native",
        "model_dir": str(model_dir),
        "model_path": str(model_path),
        "model_revision": spec["model"]["revision"],
        "model_config_sha256": digest(config_path),
        **(
            {"gpu_uuid": gpus[0]["uuid"]}
            if shared is not None
            else {"gpu_uuids": [gpu["uuid"] for gpu in gpus]}
        ),
        "fabric_interface": fabric_interface,
        "fabric_address": address,
        "router_url": router_url,
        "ucx_range": ports["ucx_range"],
        "ports": ports,
        "engine_count": count,
        "narwhal_version": provenance.installed_version(),
        "python_executable": sys.executable,
        **(recorded or {}),
    }
    _write_instance(output, spec, fleet, launch, instance)
    return output


def _materialize_direct(
    output: Path,
    spec: dict,
    *,
    refused: tuple[tuple[str, object], ...],
    **settings: Any,
) -> Path:
    """Write a direct-start instance after refusing the settings of launched engines."""
    from . import direct

    refused_names = [field for field, value in refused if value is not None]
    if refused_names:
        raise ValueError(
            f"a template that starts its engines directly takes no {', '.join(refused_names)}"
        )
    return direct.materialize(output, spec, **settings)


def _apply_settings(spec: dict, allocation: dict[str, Any], port_base: int | None) -> None:
    """Apply the engine count, memory sizing and port base overrides to the template."""
    given = {
        kind: [name for name in names if allocation[name] is not None]
        for kind, names in (("fractions", _FRACTIONS), ("mib", _MIB))
    }
    if given["fractions"] and given["mib"]:
        raise ValueError("size the engines by fractions of the GPU or in MiB, with one pair")
    for kind, names in (("fractions", _FRACTIONS), ("mib", _MIB)):
        other = _MIB if kind == "fractions" else _FRACTIONS
        if given[kind] and any(name in spec["allocation"] for name in other):
            if len(given[kind]) != len(names):
                raise ValueError(f"this template needs both {' and '.join(names)}")
            for name in other:
                spec["allocation"].pop(name, None)
    for field, allocation_value in allocation.items():
        if allocation_value is not None:
            spec["allocation"][field] = allocation_value
    if port_base is not None:
        spec["ports"].update(
            router=port_base,
            **{key: port_base + offset for key, offset in _PORT_RANGE_OFFSETS.items()},
        )


def _check_model(
    model: dict, model_dir: Path | None, model_path: Path | None
) -> tuple[Path, Path, Path]:
    """Tokenizer directory, model path and config path, checked against the pinned digests."""
    hub = Path.home() / ".cache/huggingface/hub"
    snapshot = hub / ("models--" + model["repository"].replace("/", "--")) / "snapshots"
    model_path = model_path or snapshot / model["revision"] / model.get("filename", "")
    model_dir = (
        model_dir
        or hub
        / ("models--" + model["tokenizer_repository"].replace("/", "--"))
        / "snapshots"
        / model["tokenizer_revision"]
    )
    model_dir = model_dir.expanduser().resolve(strict=True)
    model_path = model_path.expanduser().absolute()
    if "filename" not in model:
        if not model_path.is_dir():
            raise ValueError("model path must name a checkpoint directory")
        for path, expected in model_files(model, model_path).items():
            if digest(path) != expected:
                raise ValueError(f"model file {path.name} differs from the pinned revision")
    elif not model_path.is_file():
        raise ValueError("GGUF model path must name a file")
    elif model_path.name != model["filename"]:
        raise ValueError(f"template requires {model['filename']}")
    elif digest(model_path) != model["sha256"]:
        raise ValueError("GGUF file SHA-256 differs from the pinned model revision")
    elif "mm_proj_filename" in model:
        projector = model_path.parent / model["mm_proj_filename"]
        if not projector.is_file():
            raise ValueError(f"template requires {projector.name} beside {model_path.name}")
        if digest(projector) != model["mm_proj_sha256"]:
            raise ValueError(f"{projector.name} SHA-256 differs from the pinned model revision")
    config_path = model_dir / "config.json"
    if not config_path.is_file():
        raise ValueError("model directory requires config.json")
    for name, expected in model.get("tokenizer_sha256", {}).items():
        if digest(model_dir / name) != expected:
            raise ValueError(f"tokenizer file {name} differs from the pinned revision")
    return model_dir, model_path, config_path


def _allocate_gpus(
    spec: dict, gpu_uuid: str | None, gpu_uuids: list[str] | None, count: int
) -> list[dict[str, str]]:
    """GPUs of the engines, with the memory budgets checked against the free VRAM."""
    if gpu_uuids is not None:
        _check_gpu_list(gpu_uuids, count)
    per_gpu = count if gpu_uuids is None else 1
    sized = _sized_in_mib(spec)
    if not sized:
        _check_budgets(spec["allocation"], per_gpu)
    gpus = _select_gpus(_gpu_rows(), gpu_uuid, gpu_uuids, count)
    product = spec["gpu"].get("product")
    if product and gpus[0]["name"] != product:
        raise ValueError(f"template requires {product}; found {gpus[0]['name']}")
    memories = {gpu["uuid"]: gpu_memory(gpu["uuid"]) for gpu in gpus}
    total_mib = min(memory["total_mib"] for memory in memories.values())
    if total_mib < spec["gpu"].get("minimum_total_mib", 0):
        raise ValueError("GPU VRAM is below the qualified template minimum")
    if sized:
        needs = spec["allocation"]
        for name in _MIB:
            if type(needs[name]) is not int or needs[name] < 1:
                raise ValueError(f"allocation.{name} must be a positive integer")
        if needs["engine_memory_mib"] * per_gpu > needs["device_memory_mib"]:
            raise ValueError(
                f"{count} engines of {needs['engine_memory_mib']} MiB exceed the "
                f"{needs['device_memory_mib']} MiB the engines are allowed"
                if gpu_uuids is None
                else f"an engine of {needs['engine_memory_mib']} MiB exceeds the "
                f"{needs['device_memory_mib']} MiB each GPU allows"
            )
        if needs["device_memory_mib"] > total_mib:
            raise ValueError(
                f"GPU VRAM of {total_mib} MiB is below the "
                f"{needs['device_memory_mib']} MiB the engines are allowed"
            )
        share = _fraction(needs["engine_memory_mib"], total_mib)
        covering = float((Decimal(str(share)) * per_gpu).quantize(Decimal("0.0001")))
        needs.update(
            gpu_memory_utilization=share,
            device_allowance=max(_fraction(needs["device_memory_mib"], total_mib), covering),
        )
        _check_budgets(needs, per_gpu)
    fraction = spec["allocation"]["gpu_memory_utilization"]
    allowance = spec["allocation"]["device_allowance"]
    held = allowance if gpu_uuids is None else fraction
    for uuid, memory in memories.items():
        available = memory["total_mib"] - memory["used_mib"]
        required = int(memory["total_mib"] * held) + spec["gpu"]["reserve_mib"]
        if available < required:
            raise ValueError(
                ("GPU VRAM" if gpu_uuids is None else f"GPU {uuid} VRAM")
                + f" reserve failed: {available} MiB free, {required} MiB required"
            )
    return gpus


def _documents(
    output: Path,
    spec: dict,
    runtime: dict,
    gpus: list[dict[str, str]],
    shared: dict | None,
    ports: dict[str, int],
    count: int,
    fabric_interface: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Engine launch document and fleet file of the instance."""
    launch: dict[str, Any] = {
        "schema": "narwhal.engine-launch",
        "schema_version": 1,
        "engines": {},
    }
    fleet: dict[str, Any] = {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": spec["model"]["served_name"],
        "hardware": {
            "accelerator": gpus[0]["name"],
            "accelerators_per_engine": 1,
            "tensor_parallel": 1,
        },
        "engines": [],
        "slo": spec["slo"],
        "controller": {
            "min_prefill": 1,
            "min_decode": 1,
            **spec["controller"],
        },
        "profiles": {"path": str(output / "profiles.json")},
        "recovery": {"state_path": str(output / "router-state.json")},
        "engine": {
            "first_token_timeout_s": 10.0,
            **(
                {"backend": runtime["backend"], "connector": runtime["connector"]}
                if "backend" in runtime
                else {}
            ),
            **(
                {"engine_api_key_env": "NARWHAL_ENGINE_API_KEY"}
                if os.environ.get("NARWHAL_ENGINE_API_KEY")
                else {}
            ),
        },
    }
    for index in range(count):
        number = index + 1
        name = f"engine-{number}"
        engine_port = ports["engine_first"] + index
        attest_port = ports["attestation_first"] + index
        gpu = gpus[0] if shared is not None else gpus[index]
        launch["engines"][name] = {
            "accelerator": gpu["name"],
            "gpu_ids": [gpu["uuid"]],
            "tensor_parallel_size": 1,
            "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
            "accelerator_devices": [],
            "network_mode": "host",
            "transfer": {
                "transport": "ucx_tcp",
                "net_devices": fabric_interface,
                "devices": [],
                "gpu_tls": "cuda_copy",
            },
            **({"shared_device": shared} if shared is not None else {}),
            "sources": {
                "allocation": "live NVIDIA GPU UUID and VRAM discovery",
                "devices": "native CUDA runtime",
                "transfer": fabric_interface,
            },
            "runtime": runtime,
        }
        fleet["engines"].append(
            {
                "iid": f"n{number}",
                "url": f"http://127.0.0.1:{engine_port}",
                "attestation_url": f"http://127.0.0.1:{attest_port}/v1/attestation",
                "role": "prefill" if index < count // 2 else "decode",
                **({"shared_device": shared} if shared is not None else {}),
            }
        )
        selected_launch(launch, name, {})
    return launch, fleet


def _write_instance(
    output: Path, spec: dict, fleet: dict, launch: dict, instance: dict[str, Any]
) -> None:
    """Write the instance files, and remove them all when one write fails."""
    written: list[Path] = []
    try:
        for name, document in (
            ("template.json", spec),
            ("fleet.json", fleet),
            ("engine-launch.json", launch),
        ):
            write_private(output / name, json.dumps(document, indent=2) + "\n")
            written.append(output / name)
        write_private(
            output / "instance.json",
            json.dumps(instance, indent=2) + "\n",
        )
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise
