from collections.abc import Callable


# The annotations stay quoted: the remote probe defines no Callable.
def gpu_inventory(
    command: "Callable[[list[str]], str]",
) -> "tuple[str, list[dict], list[str]]":
    """Return the host's GPU runtime, its GPUs and the device nodes that every GPU needs.

    `command` runs an argument list and returns its stdout, raising when it fails. A ROCm GPU
    is a `rocminfo` agent, numbered in agent order and matched to its render device through
    the KFD topology. A CUDA GPU is an `nvidia-smi` row with its index and UUID, and its device
    node carries the minor number that the driver reports for its PCI bus ID.

    Discovery runs this function's source on engine hosts with the host's Python, so it imports
    only the standard library, inside the function.
    """
    import re
    from pathlib import Path

    gpus = []
    if Path("/dev/kfd").exists():
        runtime = "rocm"
        agents = re.split(r"(?m)^\s*Agent\s+\d+\s*$", command(["rocminfo"]))
        agents = [a for a in agents if re.search(r"Device Type:\s+GPU", a)]
        renders: dict[int, list[str]] = {}
        for node in sorted(
            Path("/sys/class/kfd/kfd/topology/nodes").glob("*"), key=lambda p: int(p.name)
        ):
            properties = dict(
                line.split(maxsplit=1)
                for line in (node / "properties").read_text().splitlines()
                if " " in line
            )
            minor = int(properties.get("drm_render_minor", "0"))
            if minor >= 128:
                location = int(properties["location_id"])
                renders.setdefault(location, []).append("/dev/dri/renderD" + str(minor))
        if sum(len(v) for v in renders.values()) != len(agents):
            raise RuntimeError("ROCm agents and KFD render-device counts differ")
        for index, agent in enumerate(agents):
            name = re.search(r"Marketing Name:\s*([^\n]+)", agent)
            if not name:
                raise RuntimeError("rocminfo GPU marketing name is missing")
            bdf = re.search(r"BDFID:\s+(\d+)", agent)
            matches = renders.get(int(bdf[1]), []) if bdf else []
            if len(matches) != 1:
                raise RuntimeError("Match each ROCm GPU PCI BDFID to one KFD render device")
            gpus.append({"id": str(index), "name": name[1].strip(), "device": matches[0]})
        common_devices = ["/dev/kfd"]
    else:
        runtime = "cuda"
        rows = command(
            ["nvidia-smi", "--query-gpu=index,name,uuid,pci.bus_id", "--format=csv,noheader"]
        ).splitlines()
        for row in rows:
            parts = [part.strip() for part in row.split(",")]
            if len(parts) < 4:
                raise RuntimeError("nvidia-smi returned a GPU row without its PCI bus ID")
            ordinal, product, uuid, bus = parts[0], ",".join(parts[1:-2]), parts[-2], parts[-1]
            # The device node carries the driver's minor number, which differs from the index
            # on a host that exposes only some of a machine's GPUs.
            domain, _, slot = bus.partition(":")
            folder = f"{int(domain, 16):04x}:{slot.lower()}"
            information = Path("/proc/driver/nvidia/gpus", folder, "information")
            try:
                text = information.read_text()
            except OSError:
                raise RuntimeError(
                    f"GPU {ordinal}: {information} is missing, so its device minor is unknown"
                ) from None
            found = re.search(r"(?m)^Device Minor:\s*(\d+)\s*$", text)
            if not found:
                raise RuntimeError(f"GPU {ordinal}: {information} names no Device Minor")
            gpus.append(
                {"id": ordinal, "name": product, "uuid": uuid, "device": "/dev/nvidia" + found[1]}
            )
        common_devices = [
            str(p) for p in (Path("/dev/nvidiactl"), Path("/dev/nvidia-uvm")) if p.exists()
        ]
    if not gpus:
        raise RuntimeError("GPU inspection returned an empty allocation")
    if any(not Path(g["device"]).exists() for g in gpus):
        raise RuntimeError("A detected GPU device is unavailable")
    return runtime, gpus, common_devices


def hca_inventory() -> "list[dict]":
    """Return each port of the host's RDMA HCAs, as sysfs shows it.

    Each port carries its HCA and number, its state and link layer, the HCA's verbs device when
    its device node exists, the HCA's network interfaces and each GID entry's type and
    interface. sysfs can list an HCA whose verbs device the host lacks; such a port has no
    `verbs`. `narwhal deploy init` runs this function's source on hosts with the host's Python,
    so it imports only the standard library, inside the function.
    """
    from pathlib import Path

    def read(path: Path) -> str:
        try:
            return path.read_text().strip()
        except OSError:
            return ""

    def number(path: Path) -> int:
        return int(path.name) if path.name.isdigit() else -1

    ports: list[dict] = []
    root = Path("/sys/class/infiniband")
    if not root.is_dir():
        return ports
    for device in sorted(root.iterdir()):
        verbs = sorted((device / "device" / "infiniband_verbs").glob("uverbs*"))
        node = f"/dev/infiniband/{verbs[0].name}" if verbs else ""
        netdevs = sorted(path.name for path in (device / "device" / "net").glob("*"))
        for port in sorted((device / "ports").glob("*"), key=number):
            gids = []
            for entry in sorted((port / "gid_attrs" / "types").glob("*"), key=number):
                kind = read(entry)
                if kind and entry.name.isdigit():
                    ndev = read(port / "gid_attrs" / "ndevs" / entry.name)
                    gids.append({"index": int(entry.name), "type": kind, "ndev": ndev})
            ports.append(
                {
                    "device": device.name,
                    "port": number(port),
                    "state": read(port / "state"),
                    "link_layer": read(port / "link_layer"),
                    "verbs": node if node and Path(node).exists() else None,
                    "netdevs": netdevs,
                    "gids": gids,
                }
            )
    return ports


def hca_counter_errors(ports: "list[str]", infiniband: str = "/sys/class/infiniband") -> "dict":
    """Return each `<hca>:<port>` of `ports` with the reason its transmit counter is
    unreadable, or None when the counter reads as a number.

    Preflight reads this counter to check that KV between `ucx_rdma` engines of one host
    crossed the HCA. A node in a network namespace other than its kernel's initial one, such
    as a node that runs as a container, lists its HCAs without counters. Discovery runs this
    function's source on engine hosts with the host's Python, so it imports only the standard
    library, inside the function.
    """
    from pathlib import Path

    found: dict = {}
    for entry in ports:
        device, _, port = entry.partition(":")
        path = Path(infiniband) / device / "ports" / (port or "1") / "counters" / "port_xmit_data"
        try:
            int(path.read_text().strip())
        except (OSError, ValueError) as error:
            found[entry] = f"{path}: {error}"
        else:
            found[entry] = None
    return found


def driver_identity(
    command: "Callable[[list[str]], str]", infiniband: str = "/sys/class/infiniband"
) -> "dict":
    """Return the versions under the host's GPUs and RDMA HCAs, which a driver or firmware
    upgrade changes along with how they perform.

    `gpu_driver` is the kernel driver: the NVIDIA driver version `nvidia-smi` reports for every
    GPU, or the amdgpu module's version, or the kernel release for the amdgpu the kernel
    builds in. `compute_driver` is the CUDA version that NVIDIA driver supports, or the ROCm
    runtime version `rocminfo` reports. `hca_firmware` maps each RDMA HCA to the firmware
    version sysfs gives, as `ibstat` shows it. An empty string is a version the host does not
    report. `command` runs an argument list and returns its stdout, raising when it fails, and
    `infiniband` is the sysfs folder that lists the HCAs.

    Discovery runs this function's source on engine hosts with the host's Python, so it imports
    only the standard library, inside the function.
    """
    import os
    import re
    from pathlib import Path

    def read(path: Path) -> str:
        try:
            return path.read_text().strip()
        except OSError:
            return ""

    if Path("/dev/kfd").exists():
        gpu = read(Path("/sys/module/amdgpu/version")) or "kernel " + os.uname().release
        found = re.search(r"(?m)^\s*Runtime Version:\s*(\S+)", command(["rocminfo"]))
        compute = "rocm " + found[1] if found else ""
    else:
        rows = command(["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"])
        gpu = ",".join(sorted({row.strip() for row in rows.splitlines() if row.strip()}))
        found = re.search(r"CUDA Version:\s*([0-9][0-9.]*)", command(["nvidia-smi"]))
        compute = "cuda " + found[1] if found else ""
    root = Path(infiniband)
    devices = sorted(root.iterdir()) if root.is_dir() else []
    return {
        "gpu_driver": gpu,
        "compute_driver": compute,
        "hca_firmware": {device.name: read(device / "fw_ver") for device in devices},
    }
