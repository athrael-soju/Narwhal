"""Engine layout, transport and fabric settings derived from the machines of a fleet."""

from __future__ import annotations

import inspect
import ipaddress
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..launch_engine.accelerators import (
    gpu_inventory,
    hca_inventory,
    nvidia_gpus,
    nvlink_matrix_peers,
)

TCP, RDMA = "ucx_tcp", "ucx_rdma"
SERVING_ENGINES = 2
GPUS_PER_ENGINE = "NARWHAL_GPUS_PER_ENGINE"
PORT_BASES = {
    "ENGINE_PORT": 8000,
    "ATTEST_PORT": 9000,
    "KV_SIDE_CHANNEL_PORT": 5600,
    "NCCL_PORT": 5700,
}
UCX_BASE, UCX_SPAN = 20000, 100

PROBE = (
    inspect.getsource(nvidia_gpus)
    + inspect.getsource(nvlink_matrix_peers)
    + inspect.getsource(gpu_inventory)
    + inspect.getsource(hca_inventory)
    + r"""
import json, subprocess, sys
from pathlib import Path

inputs = json.loads(sys.argv[1])


def command(args):
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError("Inspection failed: " + args[0])
    return result.stdout


# A host with neither driver's device node has no GPU, which is not an inspection failure.
gpu_devices = any(Path(node).exists() for node in ("/dev/kfd", "/dev/nvidiactl"))
runtime, gpus, gpu_error = None, [], None
if gpu_devices:
    try:
        runtime, gpus, _ = gpu_inventory(command)
    except (OSError, RuntimeError) as error:
        gpu_error = str(error)
model = None
if inputs["model_dir"]:
    path = Path(inputs["model_dir"]) / "config.json"
    if path.is_file():
        model = json.loads(path.read_text())
print(
    json.dumps(
        {
            "hostname": command(["hostname"]).strip(),
            "runtime": runtime,
            "gpus": gpus,
            "gpu_error": gpu_error,
            "gpu_devices": gpu_devices,
            "interfaces": json.loads(command(["ip", "-json", "address", "show"])),
            "routes": json.loads(command(["ip", "-json", "route", "show", "default"])),
            "hcas": hca_inventory(),
            "bridges": sorted(path.parent.name for path in Path("/sys/class/net").glob("*/bridge")),
            "model": model,
        }
    )
)
"""
)

NODE_PROBE = r"""addresses=$(ip -json address show)
addresses=$(printf '%s' "$addresses" | tr -d '\n')
printf 'narwhal-interfaces %s\n' "$addresses"
routes=$(ip -json route show default)
routes=$(printf '%s' "$routes" | tr -d '\n')
printf 'narwhal-routes %s\n' "$routes"
for hca in /sys/class/infiniband/*; do
  [ -d "$hca" ] || continue
  device=${hca##*/}
  verbs=-
  for entry in "$hca"/device/infiniband_verbs/uverbs*; do
    [ -e "$entry" ] && [ -e "/dev/infiniband/${entry##*/}" ] && verbs=/dev/infiniband/${entry##*/}
    break
  done
  netdevs=
  for entry in "$hca"/device/net/*; do
    [ -e "$entry" ] && netdevs="$netdevs,${entry##*/}"
  done
  for port in "$hca"/ports/*; do
    [ -d "$port" ] || continue
    number=${port##*/}
    layer=$(cat "$port/link_layer" 2>/dev/null | tr -d '\n') || layer=
    state=$(cat "$port/state" 2>/dev/null | tr -d '\n') || state=
    nets=${netdevs#,}
    printf 'narwhal-hca-port %s %s %s %s %s %s\n' "$device" "$number" "$verbs" \
      "${nets:--}" "${layer:--}" "${state:--}"
    for entry in "$port"/gid_attrs/types/*; do
      [ -e "$entry" ] || continue
      index=${entry##*/}
      kind=$(cat "$entry" 2>/dev/null | tr -d '\n') || kind=
      [ -n "$kind" ] || continue
      ndev=$(cat "$port/gid_attrs/ndevs/$index" 2>/dev/null | tr -d '\n') || ndev=
      gid=$(cat "$port/gids/$index" 2>/dev/null | tr -d '\n') || gid=
      printf 'narwhal-hca-gid %s %s %s %s %s %s\n' "$device" "$number" "$index" "${ndev:--}" \
        "${gid:--}" "$kind"
    done
    if reading=$(cat "$port/counters/port_xmit_data" 2>&1); then :; fi
    printf 'narwhal-hca %s %s\n' "$device:$number" "$(printf '%s' "$reading" | tr -d '\n')"
  done
done
echo narwhal-topology-done
"""
NODE_PROBE_DONE = "narwhal-topology-done"


def node_observation(output: str) -> dict[str, Any]:
    """Interfaces, routes and HCA ports parsed from the output of the node probe."""
    lines = output.splitlines()
    if NODE_PROBE_DONE not in lines:
        raise ValueError("the node probe ended before it listed the node's HCAs")
    found: dict[str, Any] = {"interfaces": [], "routes": [], "hcas": []}
    ports: dict[tuple[str, int], dict[str, Any]] = {}
    for line in lines:
        kind, _, rest = line.partition(" ")
        if kind in ("narwhal-interfaces", "narwhal-routes"):
            try:
                value = json.loads(rest or "[]")
            except ValueError as error:
                raise ValueError(f"the node probe's {kind[8:]} are no JSON: {error}") from None
            found[kind[8:]] = value
        elif kind == "narwhal-hca-port":
            parts = rest.split(" ", 5)
            if len(parts) < 6 or not parts[1].isdigit():
                continue
            device, number, verbs, netdevs, layer, state = parts
            port = {
                "device": device,
                "port": int(number),
                "state": "" if state == "-" else state,
                "link_layer": "" if layer == "-" else layer,
                "verbs": None if verbs == "-" else verbs,
                "netdevs": [name for name in netdevs.split(",") if name and name != "-"],
                "gids": [],
            }
            ports[(device, int(number))] = port
            found["hcas"].append(port)
        elif kind == "narwhal-hca-gid":
            parts = rest.split(" ", 5)
            if len(parts) < 6 or not parts[1].isdigit() or not parts[2].isdigit():
                continue
            device, number, index, ndev, gid, gid_type = parts
            owner = ports.get((device, int(number)))
            if owner is not None:
                owner["gids"].append(
                    {
                        "index": int(index),
                        "type": gid_type,
                        "ndev": "" if ndev == "-" else ndev,
                        "gid": "" if gid == "-" else gid,
                    }
                )
    for port in found["hcas"]:
        port["gids"].sort(key=lambda gid: gid["index"])
    return found


@dataclass
class Machine:
    """Host or Kubernetes node with its GPUs, fabric interface and HCA."""

    name: str
    label: str
    gpus: list[str]
    product: str = ""
    interface: str = ""
    interface_source: str = ""
    address: str = ""
    hca: dict[str, Any] | None = None
    hca_source: str = ""
    rdma_resource: str = ""
    gpu_resource: str = ""
    route_address: str = ""
    observed: dict[str, Any] = field(default_factory=dict)

    def port(self, name: str) -> dict[str, Any] | None:
        """Observed HCA port named as device:port, when the machine has it."""
        for port in self.observed.get("hcas") or []:
            if name == f"{port.get('device')}:{port.get('port')}":
                return dict(port)
        return None


def _global_addresses(interfaces: Sequence[Mapping[str, Any]], name: str) -> list[str]:
    found = []
    for interface in interfaces:
        if interface.get("ifname") != name:
            continue
        for entry in interface.get("addr_info", []):
            try:
                address = ipaddress.ip_address(entry.get("local", ""))
            except ValueError:
                continue
            if entry.get("scope") == "global" and not (
                address.is_loopback or address.is_link_local or address.is_multicast
            ):
                found.append(str(address))
    return found


def _family(route: Mapping[str, Any]) -> int:
    """IP version of a route."""
    for key in ("prefsrc", "gateway"):
        try:
            return ipaddress.ip_address(route.get(key, "")).version
        except ValueError:
            continue
    return 4


def _one_address(
    interfaces: Sequence[Mapping[str, Any]], name: str, family: int, source: str = ""
) -> str:
    """Single global address of an interface, preferring the route source, then the IP version."""
    addresses = _global_addresses(interfaces, name)
    if source in addresses:
        return source
    if len(addresses) == 1:
        return addresses[0]
    same = [address for address in addresses if ipaddress.ip_address(address).version == family]
    return same[0] if len(same) == 1 else ""


def interface_address(observed: Mapping[str, Any], name: str) -> str:
    """Single global address of an interface, or an empty string when it has none or several."""
    routes = _routes(observed)
    return _one_address(observed.get("interfaces") or [], name, _family(routes[0]) if routes else 4)


def _active(port: Mapping[str, Any]) -> bool:
    """Whether an HCA port is active and has a verbs device."""
    return str(port.get("state", "")).endswith("ACTIVE") and bool(port.get("verbs"))


def choose_hca(observed: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """First active HCA port with a verbs device, an addressed one when possible, and the reason."""
    ports = [port for port in observed.get("hcas", []) if _active(port)]
    if not ports:
        return None, "no ACTIVE HCA port with a verbs device"
    addressed = [
        port
        for port in ports
        if any(_global_addresses(observed["interfaces"], dev) for dev in port.get("netdevs", []))
    ]
    chosen = (addressed or ports)[0]
    where = f"discovery: the first of {len(ports)} ACTIVE HCA ports with a verbs device"
    if addressed:
        where += ", with an addressed interface"
    return dict(chosen), where


def interface_port(observed: Mapping[str, Any], interface: str) -> dict[str, Any] | None:
    """Active HCA port behind a network interface, when it has one."""
    for port in observed.get("hcas") or []:
        if _active(port) and interface in port.get("netdevs", []):
            return dict(port)
    return None


def _gid_holds(gid: str, address: str) -> bool:
    try:
        found = ipaddress.IPv6Address(gid)
        return (found.ipv4_mapped or found) == ipaddress.ip_address(address)
    except ValueError:
        return False


def roce(port: Mapping[str, Any], interface: str, address: str) -> tuple[str, int] | None:
    """RDMA mode and GID index of an HCA port for a fabric address, or None."""
    if port.get("link_layer") == "InfiniBand":
        return "infiniband", 0
    for gid in port.get("gids", []):
        if (
            gid.get("type") == "RoCE v2"
            and gid.get("ndev") == interface
            and _gid_holds(gid.get("gid", ""), address)
        ):
            return "v2", int(gid["index"])
    return None


def _routes(observed: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [route for route in observed.get("routes") or [] if route.get("dev")]


def fabric_interface(
    observed: Mapping[str, Any], label: str, hca: Mapping[str, Any] | None, why: str
) -> tuple[str, str, str]:
    """Fabric interface, address and source of a machine: the HCA's or the default route's."""
    interfaces = observed.get("interfaces") or []
    routes = _routes(observed)
    family = _family(routes[0]) if routes else 4
    candidates: list[tuple[str, str, int, str]] = []
    if hca is not None:
        candidates += [(dev, why, family, "") for dev in hca.get("netdevs", [])]
    candidates += [
        (route["dev"], "the default route's interface", _family(route), route.get("prefsrc", ""))
        for route in routes
    ]
    for name, reason, version, source in candidates:
        address = _one_address(interfaces, name, version, source)
        if address:
            return name, address, f"discovery: {reason} on {label}, {address}"
    return "", "", ""


def network(machine: Machine, observed: Mapping[str, Any], rdma: bool) -> Machine:
    """Set the HCA, fabric interface and route address of a machine from its observation."""
    machine.observed = dict(observed)
    machine.hca, machine.hca_source = choose_hca(observed)
    machine.interface, machine.address, machine.interface_source = fabric_interface(
        observed, machine.label, machine.hca if rdma else None, "the chosen HCA's interface"
    )
    machine.route_address = ""
    interfaces = observed.get("interfaces") or []
    routes = _routes(observed)
    for route in routes:
        address = _one_address(interfaces, route["dev"], _family(route), route.get("prefsrc", ""))
        if address:
            machine.route_address = address
            break
    return machine


def without_gpus(observed: Mapping[str, Any]) -> bool:
    """Whether the observation shows a host with no GPU device node and no GPU."""
    return observed.get("gpu_devices") is False and not observed.get("gpus")


def host_machine(name: str, observed: Mapping[str, Any], rdma: bool) -> Machine:
    """Machine of an SSH host built from its observation."""
    if not observed.get("gpus"):
        cause = observed.get("gpu_error") or "no GPU"
        if observed.get("gpu_devices") is False:
            cause = "the host has no GPU device node, /dev/nvidiactl or /dev/kfd"
        raise ValueError(f"{name}: GPU inspection found no GPU: {cause}")
    products = {gpu["name"] for gpu in observed["gpus"]}
    machine = Machine(
        name, name, [gpu["id"] for gpu in observed["gpus"]], product=", ".join(sorted(products))
    )
    return network(machine, observed, rdma)


def check_distinct_gpus(
    machines: Sequence[Machine],
    engines: Sequence[Engine] | None,
    fix: str,
    env: Mapping[str, str] | None = None,
) -> None:
    """Refuse two hosts that report one GPU, by its UUID, when engines on both would use it.

    Without `engines`, every GPU of each machine counts as used. An engine's GPU_IDS in `env`
    replaces the GPUs of its placement.
    """
    seen: dict[str, tuple[str, str]] = {}
    for index, machine in enumerate(machines):
        used = None
        if engines is not None:
            given_ids = [
                _value(env or {}, engine.n, "GPU_IDS", ",".join(engine.gpu_ids))
                for engine in engines
                if engine.machine == index
            ]
            used = {gpu for ids in given_ids for gpu in ids.split(",")}
        for gpu in machine.observed.get("gpus") or []:
            uuid, gpu_id = gpu.get("uuid"), str(gpu["id"])
            if not uuid or (used is not None and not {gpu_id, uuid} & used):
                continue
            label, other_id = seen.setdefault(uuid, (machine.label, gpu_id))
            if label != machine.label:
                raise ValueError(
                    f"{label} and {machine.label} report the same GPU, {uuid} (GPU {other_id} "
                    f"of {label}, GPU {gpu_id} of {machine.label}), as containers or VMs that "
                    f"share the GPUs of one machine do, and engines on both would use it; {fix}"
                )


GONE = "is gone from the cluster"


def node_not_ready(node: Mapping[str, Any] | None) -> str:
    """Reason a Kubernetes node is not ready, or an empty string for a ready node."""
    if node is None:
        return GONE
    for condition in (node.get("status") or {}).get("conditions") or []:
        if condition.get("type") == "Ready":
            if condition.get("status") == "True":
                return ""
            since = condition.get("lastTransitionTime")
            return f"is Ready {condition.get('status')}" + (f" since {since}" if since else "")
    return "reports no Ready condition"


def _resource(allocatable: Mapping[str, Any], match: Callable[[str], bool]) -> dict[str, int]:
    """Positive allocatable resources of a node whose names match."""
    found = {}
    for name, amount in allocatable.items():
        try:
            count = int(str(amount))
        except ValueError:
            continue
        if count > 0 and match(name):
            found[name] = count
    return found


def _gpu(name: str) -> bool:
    return name.endswith("/gpu")


def _rdma(name: str) -> bool:
    return "rdma" in name or "hca" in name


_EXCLUDING = ("NoSchedule", "NoExecute")
CONDITION_TAINTS = "node.kubernetes.io/"


def tolerates(toleration: Mapping[str, Any], taint: Mapping[str, Any]) -> bool:
    """Whether a toleration matches a taint."""
    effect, key = toleration.get("effect") or "", toleration.get("key") or ""
    if (effect and effect != taint.get("effect")) or (key and key != taint.get("key")):
        return False
    if toleration.get("operator") == "Exists":
        return True
    return (toleration.get("value") or "") == (taint.get("value") or "")


def untolerated(
    node: Mapping[str, Any],
    resources: Sequence[str] = (),
    tolerations: Sequence[Mapping[str, Any]] = (),
) -> list[str]:
    """Taints of a node that keep engine pods off it."""
    found = []
    for taint in (node.get("spec") or {}).get("taints") or []:
        key, effect = str(taint.get("key") or ""), str(taint.get("effect") or "")
        if any(tolerates(toleration, taint) for toleration in tolerations):
            continue
        if effect in _EXCLUDING and key not in resources:
            value = f"={taint['value']}" if taint.get("value") else ""
            found.append(f"{key}{value}:{effect}")
    return found


def tainted(taints: Sequence[str]) -> str:
    """Phrase that names the taints not tolerated by the engine pods."""
    one = len(taints) == 1
    return (
        f"carries the {'taint' if one else 'taints'} {', '.join(taints)}, which the engine "
        f"pods do not tolerate"
    )


def node_machines(
    nodes: Sequence[Mapping[str, Any]],
    chosen: Sequence[str],
    gpu_resource: str = "",
    tolerations: Sequence[Mapping[str, Any]] = (),
) -> tuple[list[Machine], list[str]]:
    """Machines of the usable Kubernetes nodes and the reasons for the skipped ones."""
    machines, skipped = [], []
    by_name = {str(node["metadata"]["name"]): node for node in nodes}
    missing = [name for name in chosen if name not in by_name]
    if missing:
        raise ValueError(f"the cluster has no node {', '.join(missing)}")
    for name in chosen or sorted(by_name):
        node = by_name[name]
        allocatable = (node.get("status") or {}).get("allocatable") or {}
        gpus = _resource(allocatable, (lambda r: r == gpu_resource) if gpu_resource else _gpu)
        why = node_not_ready(node)
        if (node.get("spec") or {}).get("unschedulable"):
            why = "is cordoned"
        if not gpus:
            why = why or f"offers no {gpu_resource or 'GPU resource'}"
        rdma = _resource(allocatable, _rdma)
        if not why and (taints := untolerated(node, [*gpus, *rdma], tolerations)):
            why = tainted(taints)
        if why:
            if chosen:
                raise ValueError(f"node {name} {why}")
            skipped.append(f"node {name} {why}")
            continue
        resource, count = sorted(gpus.items())[0]
        machines.append(
            Machine(
                name,
                f"node {name}",
                [str(index) for index in range(count)],
                gpu_resource=resource,
                rdma_resource=sorted(rdma)[0] if rdma else "",
            )
        )
    if not machines:
        raise ValueError("the cluster has no Ready, schedulable node with a GPU resource")
    return machines, skipped


@dataclass(frozen=True)
class Engine:
    """Placement of one engine: its number, machine, slot and GPUs."""

    n: int
    machine: int
    slot: int
    gpu_ids: tuple[str, ...]


def per_machine(count: int, *, node_loss: bool, gpus: int | None = None) -> int:
    """Engines on each machine that give the fleet enough serving engines."""
    fewest = math.ceil(SERVING_ENGINES / count)
    if node_loss:
        for per in range(fewest, max(fewest, gpus or 0) + 1):
            if per * (count - 1) >= SERVING_ENGINES:
                return per
    return fewest


def placement(count: int, *, node_loss: bool = False) -> list[int]:
    """Machine index of each engine, in engine order."""
    per = per_machine(count, node_loss=node_loss) if count else 0
    return [index for _ in range(per) for index in range(count)]


def survives(engines: Sequence[Engine]) -> bool:
    """Whether the fleet keeps enough serving engines through the loss of any one machine."""
    machines = {engine.machine for engine in engines}
    return all(
        sum(engine.machine != lost for engine in engines) >= SERVING_ENGINES for lost in machines
    )


def assign(
    machines: Sequence[Machine], places: Sequence[int], per_engine: int | None = None
) -> list[Engine]:
    """Engines for the given places, each with an equal share of the GPUs of its machine."""
    held = [places.count(index) for index in range(len(machines))]
    if per_engine is not None:
        short = [
            f"{machine.label} has {len(machine.gpus)} {'GPU' if len(machine.gpus) == 1 else 'GPUs'}"
            f", and spec.engines.nodes places {count} "
            f"{'engine' if count == 1 else 'engines'} there with spec.engines.gpusPerEngine "
            f"{per_engine} each, {count * per_engine} GPUs"
            for machine, count in zip(machines, held, strict=True)
            if count * per_engine > len(machine.gpus)
        ]
        if short:
            raise ValueError("; ".join(short))
    short = [
        f"{machine.label} has {len(machine.gpus)} GPUs for {count} engines, one each at least"
        for machine, count in zip(machines, held, strict=True)
        if count > len(machine.gpus)
    ]
    if short:
        raise ValueError("; ".join(short))
    share = per_engine or min(
        len(m.gpus) // count for m, count in zip(machines, held, strict=True) if count
    )
    engines: list[Engine] = []
    slots = [0] * len(machines)
    for n, index in enumerate(places, start=1):
        slot = slots[index]
        slots[index] += 1
        ids = tuple(machines[index].gpus[slot * share : (slot + 1) * share])
        engines.append(Engine(n, index, slot, ids))
    return engines


def layout(machines: Sequence[Machine], *, node_loss: bool) -> tuple[list[Engine], str]:
    """Engines spread evenly over the machines and the sentence that explains the layout."""
    count = len(machines)
    per = per_machine(count, node_loss=node_loss, gpus=min(len(m.gpus) for m in machines))
    engines = assign(machines, [index for _ in range(per) for index in range(count)])
    kind = "node" if node_loss else "host"
    share = len(engines[0].gpu_ids)
    why = (
        f"{per} {'engine' if per == 1 else 'engines'} on each of {count} "
        f"{kind if count == 1 else kind + 's'}, each engine with {share} "
        f"{'GPU' if share == 1 else 'GPUs'}"
    )
    if node_loss and survives(engines):
        why += f", so the fleet keeps {SERVING_ENGINES} engines through the loss of any one node"
    return engines, why


def layout_by_gpus(machines: Sequence[Machine], per_engine: int) -> tuple[list[Engine], str]:
    """Engines that each take a fixed number of GPUs and the sentence that explains the layout."""
    if per_engine < 1:
        raise ValueError("an engine takes one GPU at least")
    uneven = [
        f"{machine.label} has {len(machine.gpus)} {'GPU' if len(machine.gpus) == 1 else 'GPUs'}"
        for machine in machines
        if not machine.gpus or len(machine.gpus) % per_engine
    ]
    if uneven:
        raise ValueError(
            f"{'; '.join(uneven)}, which {per_engine} does not divide: the engines of a host "
            "share its GPUs equally"
        )
    counts = [len(machine.gpus) // per_engine for machine in machines]
    if sum(counts) < SERVING_ENGINES:
        raise ValueError(
            f"{per_engine} GPUs for each engine leaves {sum(counts)} engine on "
            f"{', '.join(machine.label for machine in machines)}; a fleet needs "
            f"{SERVING_ENGINES}, one to prefill and one to decode"
        )
    places = [
        index for slot in range(max(counts)) for index, count in enumerate(counts) if slot < count
    ]
    engines = assign(machines, places)
    held = ", ".join(
        f"{count} on {machine.label}" for machine, count in zip(machines, counts, strict=True)
    )
    why = (
        f"{len(engines)} engines, each with {per_engine} "
        f"{'GPU' if per_engine == 1 else 'GPUs'}: {held}"
    )
    return engines, why


def gpus_per_engine(env: Mapping[str, str]) -> int | None:
    """GPUs for each engine set by the fleet, when it sets them."""
    value = env.get(GPUS_PER_ENGINE)
    if value is None:
        return None
    if not value.isdecimal() or int(value) < 1:
        raise ValueError("spec.engines.gpusPerEngine must be a whole number of at least 1")
    return int(value)


def default_ports(n: int) -> dict[str, str]:
    """Default ports of an engine, keyed by variable name."""
    low = UCX_BASE + UCX_SPAN * (n - 1)
    return {
        **{name: str(base + n) for name, base in PORT_BASES.items()},
        "UCX_TCP_PORT_RANGE": f"{low}-{low + UCX_SPAN - 1}",
    }


def given(env: Mapping[str, str], n: int, name: str) -> bool:
    """Whether the fleet sets a variable for an engine or for all engines."""
    return f"NARWHAL_NODE_{n}_{name}" in env or f"NARWHAL_{name}" in env


def no_hca(machine: Machine) -> str:
    """Reason a machine has no usable HCA, or an empty string when it has one."""
    return "" if machine.hca is not None else machine.hca_source or "no HCA port was inspected"


def nvlink_mesh(
    machines: Sequence[Machine], engines: Sequence[Engine], env: Mapping[str, str] | None = None
) -> bool:
    """Whether the engines share one machine with NVLink from each engine's GPUs to the others'.

    An engine's GPU_IDS in `env`, as indices or UUIDs, replaces the GPUs of its placement.
    """
    used = {engine.machine for engine in engines}
    if len(used) != 1:
        return False
    gpus = {
        name: gpu
        for gpu in machines[used.pop()].observed.get("gpus") or []
        for name in (str(gpu["id"]), gpu.get("uuid"))
        if name
    }
    owned = [
        [
            gpus.get(gpu)
            for gpu in _value(env or {}, engine.n, "GPU_IDS", ",".join(engine.gpu_ids)).split(",")
            if gpu
        ]
        for engine in engines
    ]
    for own in owned:
        if not own or any(gpu is None or "nvlink" not in gpu for gpu in own):
            return False
        reached = set.intersection(*(set(gpu["nvlink"]) for gpu in own if gpu is not None))
        others = {
            str(gpu["id"])
            for other in owned
            if other is not own
            for gpu in other
            if gpu is not None
        }
        if not others <= reached:
            return False
    return True


def transport(
    env: Mapping[str, str],
    machines: Sequence[Machine],
    engines: Sequence[Engine],
    *,
    lacking: Callable[[Machine], str] = no_hca,
) -> tuple[str, str]:
    """KV transport of the engines and the reason for it."""
    if "NARWHAL_TRANSFER_TRANSPORT" in env:
        return env["NARWHAL_TRANSFER_TRANSPORT"], "the fleet"
    used = [machines[index] for index in sorted({engine.machine for engine in engines})]
    if len(used) < 2:
        return TCP, "the engines share one machine, so their KV crosses no fabric"
    missing = [f"{machine.label}: {why}" for machine in used if (why := lacking(machine))]
    if missing:
        return TCP, f"ucx_rdma needs an HCA on every engine machine; {'; '.join(missing)}"
    return RDMA, "the engines span machines that each have an ACTIVE HCA port"


MEASURED = ("RDMA_GID_INDEX", "RDMA_ROCE_MODE")
_MEASURED = re.compile(rf"NARWHAL_NODE_([1-9][0-9]*)_({'|'.join(MEASURED)})")


def overlay(env: Mapping[str, str], derived: Mapping[str, str]) -> dict[str, str]:
    """Environment with the derived values added, where the RDMA settings of the fleet win."""
    found = {**env, **derived}
    for name in derived:
        match = _MEASURED.fullmatch(name)
        if match and given(env, int(match[1]), match[2]):
            if name in env:
                found[name] = env[name]
            else:
                del found[name]
    return found


def product(record: Mapping[str, Any]) -> dict[str, Any]:
    """Topology record without its sources."""
    return {key: value for key, value in record.items() if key != "sources"}


@dataclass
class Derived:
    """Values derived by discovery for each engine, with their sources, GPU product and NVLink."""

    values: dict[str, str] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)
    engines: list[dict[str, Any]] = field(default_factory=list)
    fallback: dict[str, str] = field(default_factory=dict)
    gpu_product: str = ""
    nvlink: bool = False

    def put(self, env: Mapping[str, str], n: int, name: str, value: str, source: str) -> None:
        """Record a derived value for an engine unless the fleet sets it."""
        variable = f"NARWHAL_NODE_{n}_{name}"
        if not given(env, n, name):
            self.values[variable] = value
            self.sources[variable] = source
        elif name in MEASURED:
            self.fallback[variable] = value

    def written(self) -> dict[str, str]:
        """Derived values to write, with fallbacks for the RDMA settings set by the fleet."""
        return {**self.fallback, **self.values}

    def record(self) -> dict[str, Any]:
        """Topology record of the engines, derived values and sources."""
        return {
            "engines": self.engines,
            "derived": dict(sorted(self.values.items())),
            "sources": dict(sorted(self.sources.items())),
        }

    def product(self) -> dict[str, Any]:
        """Topology record without its sources."""
        return product(self.record())


def derive(
    env: Mapping[str, str],
    machines: Sequence[Machine],
    engines: Sequence[Engine],
    *,
    node_variable: str | None = None,
) -> Derived:
    """Derived GPU, port, fabric and RDMA settings of every engine."""
    found = Derived()
    kind, why = transport(env, machines, engines)
    if not any(re.fullmatch(r"NARWHAL_(NODE_[0-9]+_)?TRANSFER_TRANSPORT", name) for name in env):
        found.values["NARWHAL_TRANSFER_TRANSPORT"] = kind
        found.sources["NARWHAL_TRANSFER_TRANSPORT"] = f"discovery: {why}"
    merged = {**env, **found.values}
    for engine in engines:
        n, machine = engine.n, machines[engine.machine]
        if node_variable is not None:
            found.put(env, n, node_variable, machine.name, f"discovery: {machine.label}")
        found.put(
            env,
            n,
            "GPU_IDS",
            ",".join(engine.gpu_ids),
            f"discovery: share {engine.slot + 1} of the GPUs of {machine.label}",
        )
        for name, value in default_ports(n).items():
            found.put(env, n, name, value, f"the default port of engine {n}")
        rdma = _value(merged, n, "TRANSFER_TRANSPORT", TCP) == RDMA
        hca, source = machine.hca, machine.hca_source + f" of {machine.label}"
        interface, interface_source = machine.interface, machine.interface_source
        address = machine.address
        named = _value(env, n, "TRANSFER_NET_DEVICES", "")
        wanted = _value(env, n, "FABRIC_INTERFACE", "")
        port = interface_port(machine.observed, wanted) if wanted else None
        if rdma and not named and port is not None and port != hca:
            hca = port
            source = (
                f"discovery: the HCA port of {wanted}, the interface the fleet names, on "
                f"{machine.label}"
            )
        if rdma and named and (hca is None or named != f"{hca['device']}:{hca['port']}"):
            hca = machine.port(named)
            source = f"discovery: the HCA port {named} the fleet names, on {machine.label}"
            interface, address, interface_source = (
                fabric_interface(machine.observed, machine.label, hca, f"the interface of {named}")
                if hca is not None
                else ("", "", "")
            )
        if interface:
            found.put(env, n, "FABRIC_INTERFACE", interface, interface_source)
        chosen = _value({**merged, **found.values}, n, "FABRIC_INTERFACE", "")
        if chosen and (chosen != interface or not address):
            address = interface_address(machine.observed, chosen)
            interface_source = f"discovery: {chosen} on {machine.label}, {address}"
        if node_variable is None and chosen and address:
            found.put(env, n, "IP", address, interface_source)
        if rdma and hca is not None:
            found.put(env, n, "TRANSFER_NET_DEVICES", f"{hca['device']}:{hca['port']}", source)
            if hca.get("verbs"):
                found.put(env, n, "TRANSFER_DEVICES", json.dumps([hca["verbs"]]), source)
            mode = roce(hca, chosen, _value(env, n, "IP", address))
            if mode is not None:
                link = f"discovery: the {hca.get('link_layer')} port of {machine.label}"
                found.put(env, n, "RDMA_ROCE_MODE", mode[0], link)
                found.put(env, n, "RDMA_GID_INDEX", str(mode[1]), link)
        values = {**env, **found.values}
        found.engines.append(
            {
                "role": f"engine-{n}",
                "machine": machine.name,
                "slot": engine.slot,
                **{
                    key.lower(): _value(values, n, key, "")
                    for key in (
                        "GPU_IDS",
                        "FABRIC_INTERFACE",
                        "TRANSFER_TRANSPORT",
                        "TRANSFER_NET_DEVICES",
                        "RDMA_GID_INDEX",
                        "RDMA_ROCE_MODE",
                        *PORT_BASES,
                        "UCX_TCP_PORT_RANGE",
                    )
                },
            }
        )
    return found


def _value(env: Mapping[str, str], n: int, name: str, default: str) -> str:
    return env.get(f"NARWHAL_NODE_{n}_{name}", env.get(f"NARWHAL_{name}", default))
