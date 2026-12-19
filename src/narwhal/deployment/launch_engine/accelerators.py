"""GPU and HCA inventory of an engine host."""

from collections.abc import Callable

HCA_COUNTERS_MISSING = "missing"


def nvidia_gpus(rows: str) -> "list[tuple[str, str, str, str]]":
    """Index, name, UUID and PCI bus ID of each GPU in nvidia-smi --query-gpu output."""
    found = []
    for row in rows.splitlines():
        parts = [part.strip() for part in row.split(",")]
        if len(parts) < 4:
            raise RuntimeError("nvidia-smi returned a GPU row without its PCI bus ID")
        found.append((parts[0], ",".join(parts[1:-2]), parts[-2], parts[-1]))
    return found


def nvlink_matrix_peers(matrix: str) -> "dict[str, list[str]] | None":
    """GPU indices that each GPU reaches over NVLink in nvidia-smi topo -p2p n output, or None."""
    import re

    lines = [line.split() for line in re.sub(r"\x1b\[[0-9;]*m", "", matrix).splitlines()]
    header = next((cells for cells in lines if cells and cells[0] == "GPU0"), [])
    columns = [cell[3:] for cell in header if re.fullmatch(r"GPU[0-9]+", cell)]
    peers = {
        cells[0][3:]: [c for c, mark in zip(columns, cells[1:], strict=False) if mark == "OK"]
        for cells in lines
        if len(cells) == len(columns) + 1 and re.fullmatch(r"GPU[0-9]+", cells[0])
    }
    return peers if columns and set(peers) == set(columns) else None


def gpu_inventory(
    command: "Callable[[list[str]], str]",
) -> "tuple[str, list[dict], list[str]]":
    """GPU runtime, GPUs and shared device nodes of the host."""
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
            # DRM render nodes take minors from 128.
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
        )
        for ordinal, product, uuid, bus in nvidia_gpus(rows):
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
        try:
            matrix = command(["nvidia-smi", "topo", "-p2p", "n"])
        except (OSError, RuntimeError):
            matrix = ""
        peers = nvlink_matrix_peers(matrix)
        if peers is not None:
            for gpu in gpus:
                gpu["nvlink"] = peers.get(gpu["id"], [])
        common_devices = [
            str(p) for p in (Path("/dev/nvidiactl"), Path("/dev/nvidia-uvm")) if p.exists()
        ]
    if not gpus:
        raise RuntimeError("GPU inspection returned an empty allocation")
    if any(not Path(g["device"]).exists() for g in gpus):
        raise RuntimeError("A detected GPU device is unavailable")
    return runtime, gpus, common_devices


def hca_inventory() -> "list[dict]":
    """RDMA ports of the host with their state, link layer and GIDs."""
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
                    gid = read(port / "gids" / entry.name)
                    gids.append({"index": int(entry.name), "type": kind, "ndev": ndev, "gid": gid})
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
    """Problem reading the transmit counter of each HCA port, None for a readable counter."""
    from pathlib import Path

    found: dict = {}
    for entry in ports:
        device, _, port = entry.partition(":")
        path = Path(infiniband) / device / "ports" / (port or "1") / "counters" / "port_xmit_data"
        if path.parent.parent.is_dir() and not path.exists():
            found[entry] = "missing"
            continue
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
    """GPU driver, compute runtime and HCA firmware versions of the host."""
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
