"""The engine topology of a fleet: its machines, the engines on each and their fabric values.

`discover` derives it from the inventory. On SSH hosts it reads a read-only inspection of each
engine host. On Kubernetes it reads the cluster's Ready, schedulable GPU nodes and a probe Job on
each node's host network. A value the fleet sets, in `spec.engines.nodes[]`, a fleet-wide field or a
`NARWHAL_NODE_<n>_*` launch entry, takes precedence over the derived one. `init` uses the same
derivation to check the hosts or nodes. `plan` uses it on SSH hosts to price its first-token
estimate.
"""

from __future__ import annotations

import inspect
import ipaddress
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .launch_engine.accelerators import gpu_inventory, hca_inventory

TCP, RDMA = "ucx_tcp", "ucx_rdma"
# The engines a fleet needs to serve: one prefill and one decode, the routers' default role
# floors. Engine monitoring moves an engine between roles to fill a floor, so after a node
# loss the fleet serves while this many engines remain on the other nodes.
SERVING_ENGINES = 2
# The variable of the fleet's spec.engines.gpusPerEngine, the GPUs each engine takes.
GPUS_PER_ENGINE = "NARWHAL_GPUS_PER_ENGINE"
# Where no field sets them, engine n, the first being 1, takes engine port 8000+n,
# attestation port 9000+n, side channel port 5600+n and 100 UCX TCP ports from
# 20000+100(n-1), so engines that share a machine never share a port.
PORT_BASES = {"ENGINE_PORT": 8000, "ATTEST_PORT": 9000, "KV_SIDE_CHANNEL_PORT": 5600}
UCX_BASE, UCX_SPAN = 20000, 100

# Read-only inspection of one SSH host: its GPUs, network interfaces, default routes and RDMA
# HCA ports, and the model's config.json when `model_dir` holds one. It reuses the launcher's
# GPU and HCA inventory.
PROBE = (
    inspect.getsource(gpu_inventory)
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
            "model": model,
        }
    )
)
"""
)

# The node probe: the same network inspection as a shell script, for the interface probe Job on a
# node's host network. It runs in the narwhal-host image or the fleet's spec.images.host and needs
# only `ip`, not Python. Each HCA port prints one `narwhal-hca-port` line, one `narwhal-hca-gid`
# line for each of its GID entries, and its transmit counter as a `narwhal-hca` line. As the SSH
# inspection does, it names an HCA's verbs device only where the device node exists. In a pod, that
# is the device the RDMA resource gave it, which the engine pods get the same way. A node that runs
# as a container lists every HCA of its machine in sysfs and holds the device nodes of some.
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
      printf 'narwhal-hca-gid %s %s %s %s %s\n' "$device" "$number" "$index" "${ndev:--}" "$kind"
    done
    if reading=$(cat "$port/counters/port_xmit_data" 2>&1); then :; fi
    printf 'narwhal-hca %s %s\n' "$device:$number" "$(printf '%s' "$reading" | tr -d '\n')"
  done
done
echo narwhal-topology-done
"""
NODE_PROBE_DONE = "narwhal-topology-done"


def node_observation(output: str) -> dict[str, Any]:
    """Return the interfaces, default routes and HCA ports that the node probe printed.

    The result has the shape of the SSH inspection. Raises `ValueError` for output that ends early
    or holds invalid JSON.
    """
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
            parts = rest.split(" ", 4)
            if len(parts) < 5 or not parts[1].isdigit() or not parts[2].isdigit():
                continue
            device, number, index, ndev, gid_type = parts
            owner = ports.get((device, int(number)))
            if owner is not None:
                owner["gids"].append(
                    {"index": int(index), "type": gid_type, "ndev": "" if ndev == "-" else ndev}
                )
    # The shell lists a port's GIDs in glob order: 0, 1, 10, 11, ..., 2. The SSH inspection sorts
    # them by index, and `roce` takes the first that fits, so both targets sort.
    for port in found["hcas"]:
        port["gids"].sort(key=lambda gid: gid["index"])
    return found


@dataclass
class Machine:
    """An SSH host or a Kubernetes node that runs engines."""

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
    # The address of the default route's interface, where the routers listen on SSH hosts.
    route_address: str = ""
    # The inspection the machine's network values come from: its interfaces, default routes
    # and HCA ports.
    observed: dict[str, Any] = field(default_factory=dict)

    def port(self, name: str) -> dict[str, Any] | None:
        """Return the inspected HCA port `name` (`<device>:<port>`), or None when there is none."""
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
    """Return the IP version of a default route, from its source or gateway.

    The version is 4 when the route has neither, since `ip route show default` lists IPv4 routes.
    """
    for key in ("prefsrc", "gateway"):
        try:
            return ipaddress.ip_address(route.get(key, "")).version
        except ValueError:
            continue
    return 4


def _one_address(
    interfaces: Sequence[Mapping[str, Any]], name: str, family: int, source: str = ""
) -> str:
    """Return the global address of interface `name`, or "" when none is unambiguous.

    The address is `source` when the interface holds it, else its only global address, else on a
    dual-stack interface its only address of IP version `family`.
    """
    addresses = _global_addresses(interfaces, name)
    if source in addresses:
        return source
    if len(addresses) == 1:
        return addresses[0]
    same = [address for address in addresses if ipaddress.ip_address(address).version == family]
    return same[0] if len(same) == 1 else ""


def interface_address(observed: Mapping[str, Any], name: str) -> str:
    """Return the global address of interface `name` that `observed` shows, or "".

    On a dual-stack interface it is the address of the first default route's IP version.
    """
    routes = _routes(observed)
    return _one_address(observed.get("interfaces") or [], name, _family(routes[0]) if routes else 4)


def _active(port: Mapping[str, Any]) -> bool:
    return str(port.get("state", "")).endswith("ACTIVE") and bool(port.get("verbs"))


def choose_hca(observed: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Return the HCA port the engine sends KV through, and why.

    The port is the first ACTIVE one with a verbs device. A port whose HCA has a network interface
    with a global address comes first.
    """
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
    """Return the first ACTIVE HCA port with a verbs device on `interface`, or None."""
    for port in observed.get("hcas") or []:
        if _active(port) and interface in port.get("netdevs", []):
            return dict(port)
    return None


def roce(port: Mapping[str, Any], interface: str) -> tuple[str, int] | None:
    """Return the RoCE mode and GID index of `port`, as Fabric qualification inputs describes."""
    if port.get("link_layer") == "InfiniBand":
        return "infiniband", 0
    for gid in port.get("gids", []):
        if gid.get("type") == "RoCE v2" and (not interface or gid.get("ndev") == interface):
            return "v2", int(gid["index"])
    return None


def _routes(observed: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [route for route in observed.get("routes") or [] if route.get("dev")]


def fabric_interface(
    observed: Mapping[str, Any], label: str, hca: Mapping[str, Any] | None, why: str
) -> tuple[str, str, str]:
    """Return the interface that the KV of machine `label` takes, its address and its source.

    The interface is the first one of `hca` with one global address, with `why` naming that HCA,
    else the default route's. The result is ("", "", "") when neither has one.
    """
    interfaces = observed.get("interfaces") or []
    routes = _routes(observed)
    # On a dual-stack interface, the address of the default route's IP version.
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
    """Fill `machine` with the HCA port, fabric interface and route address that `observed` shows.

    With `rdma`, the engines' KV prefers the chosen HCA's interface over the default route's.
    """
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
    """Return whether `observed` shows a host with no GPU at all.

    A host whose GPUs the inspection failed to read does not count.
    """
    return observed.get("gpu_devices") is False and not observed.get("gpus")


def host_machine(name: str, observed: Mapping[str, Any], rdma: bool) -> Machine:
    """Return the SSH host `name` as the inspection `observed` shows it.

    Raises `ValueError` for a host whose inspection found no GPU.
    """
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


# Why a Node that is gone is not Ready.
GONE = "is gone from the cluster"


def node_not_ready(node: Mapping[str, Any] | None) -> str:
    """Why a Node is not Ready, or "" when it is."""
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


# The taint effects that keep a pod without a matching toleration off a node.
_EXCLUDING = ("NoSchedule", "NoExecute")
# Taints Kubernetes sets itself for a node's condition, such as one that is not Ready.
CONDITION_TAINTS = "node.kubernetes.io/"


def tolerates(toleration: Mapping[str, Any], taint: Mapping[str, Any]) -> bool:
    """Return whether `toleration` matches `taint`, as the Kubernetes scheduler matches them."""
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
    """Return each taint of `node` that keeps the engine pods off it, as `key[=value]:effect`.

    Every NoSchedule and NoExecute taint counts unless one of `tolerations`, the fleet's, matches
    it. A taint whose key is one of `resources`, the extended resources the pods request, does not
    count. Clusters that taint a GPU node by its resource name, such as `nvidia.com/gpu`, add the
    toleration to each pod that requests the resource.
    """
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
    """Why a node that carries `taints` takes no engine pod."""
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
    """Return the Ready, schedulable GPU nodes (or the `chosen` ones) and the nodes skipped.

    `gpu_resource`, when the fleet names it, is the GPU resource each node must offer. A node whose
    taints keep the engine pods off it, which carry the fleet's `tolerations`, is not schedulable
    for them.
    """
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


# The layout.


@dataclass(frozen=True)
class Engine:
    """Engine `n` on machine `machine`, the `slot`-th there, with its GPU IDs."""

    n: int
    machine: int
    slot: int
    gpu_ids: tuple[str, ...]


def per_machine(count: int, *, node_loss: bool, gpus: int | None = None) -> int:
    """Return how many engines each of `count` machines runs.

    The count is the fewest that give the fleet SERVING_ENGINES engines. With `node_loss`, it is the
    fewest that keep that many through the loss of any one machine, within the fewest GPUs a machine
    has, `gpus`.
    """
    fewest = math.ceil(SERVING_ENGINES / count)
    if node_loss:
        for per in range(fewest, max(fewest, gpus or 0) + 1):
            if per * (count - 1) >= SERVING_ENGINES:
                return per
    return fewest


def placement(count: int, *, node_loss: bool = False) -> list[int]:
    """Return the machine of each engine, by index, before any machine is inspected.

    Each machine gets `per_machine` engines, the first engine of every machine before any second
    one.
    """
    per = per_machine(count, node_loss=node_loss) if count else 0
    return [index for _ in range(per) for index in range(count)]


def survives(engines: Sequence[Engine]) -> bool:
    """Whether SERVING_ENGINES engines remain after the loss of any one machine."""
    machines = {engine.machine for engine in engines}
    return all(
        sum(engine.machine != lost for engine in engines) >= SERVING_ENGINES for lost in machines
    )


def assign(
    machines: Sequence[Machine], places: Sequence[int], per_engine: int | None = None
) -> list[Engine]:
    """Return the engines at `places`, engine n on machine `places[n - 1]`.

    Each engine takes `per_engine` GPUs, the fleet's `spec.engines.gpusPerEngine`. Without it, each
    takes an equal share: the GPUs of the machine with the fewest per engine, divided evenly.
    Raises `ValueError` when a machine has fewer GPUs than its engines take.
    """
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
    """Return the engines on `machines` and why.

    Each machine runs `per_machine` engines, each with an equal share of the GPUs.
    """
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
    """Return the engines on `machines` when each takes `per_engine` GPUs, and why.

    Every machine runs as many engines as its GPUs hold, the first engine of every machine before
    any second one. Raises `ValueError` when `per_engine` does not divide a machine's GPUs, or when
    the fleet would hold fewer than SERVING_ENGINES engines.
    """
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
    """Return the GPUs each engine takes, from `GPUS_PER_ENGINE`, or None where the fleet sets none.

    Raises `ValueError` for a value that is not a whole number of at least 1.
    """
    value = env.get(GPUS_PER_ENGINE)
    if value is None:
        return None
    if not value.isdecimal() or int(value) < 1:
        raise ValueError("spec.engines.gpusPerEngine must be a whole number of at least 1")
    return int(value)


def default_ports(n: int) -> dict[str, str]:
    """Return the ports engine `n` takes where no field sets them, by variable name."""
    low = UCX_BASE + UCX_SPAN * (n - 1)
    return {
        **{name: str(base + n) for name, base in PORT_BASES.items()},
        "UCX_TCP_PORT_RANGE": f"{low}-{low + UCX_SPAN - 1}",
    }


# The derivation: each engine's variables, where the fleet sets none.


def given(env: Mapping[str, str], n: int, name: str) -> bool:
    """Whether the fleet sets `name` for engine `n`, as its own or as the fleet's value."""
    return f"NARWHAL_NODE_{n}_{name}" in env or f"NARWHAL_{name}" in env


def no_hca(machine: Machine) -> str:
    """Why `machine` cannot send KV over ucx_rdma, or "" when it can."""
    return "" if machine.hca is not None else machine.hca_source or "no HCA port was inspected"


def transport(
    env: Mapping[str, str],
    machines: Sequence[Machine],
    engines: Sequence[Engine],
    *,
    lacking: Callable[[Machine], str] = no_hca,
) -> tuple[str, str]:
    """Return the engines' transport and why.

    The transport is the fleet's when it names one, else ucx_rdma when the engines span machines
    that each can send KV over it, else ucx_tcp. `lacking` says why a machine cannot.
    """
    if "NARWHAL_TRANSFER_TRANSPORT" in env:
        return env["NARWHAL_TRANSFER_TRANSPORT"], "the fleet"
    used = [machines[index] for index in sorted({engine.machine for engine in engines})]
    if len(used) < 2:
        return TCP, "the engines share one machine, so their KV crosses no fabric"
    missing = [f"{machine.label}: {why}" for machine in used if (why := lacking(machine))]
    if missing:
        return TCP, f"ucx_rdma needs an HCA on every engine machine; {'; '.join(missing)}"
    return RDMA, "the engines span machines that each have an ACTIVE HCA port"


# The derived variables a fleet's value changes without rerunning `discover`: they belong to
# the `fabric_test` input, whose change reruns `fabric-edge` alone.
MEASURED = ("RDMA_GID_INDEX", "RDMA_ROCE_MODE")
_MEASURED = re.compile(rf"NARWHAL_NODE_([1-9][0-9]*)_({'|'.join(MEASURED)})")


def overlay(env: Mapping[str, str], derived: Mapping[str, str]) -> dict[str, str]:
    """Return `env`, the fleet's variables, with `derived` laid over it.

    `derived` holds the variables a passed `discover` wrote. An engine's GID index or RoCE mode that
    the fleet sets stays the fleet's, even when the fleet set it after `discover` derived its own.
    Only `fabric-edge` reruns when it changes.
    """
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
    """Return the `topology` product of `discover`: the record without its sources.

    The digest of the product changes only with a value, never with the prose of a source such as an
    address.
    """
    return {key: value for key, value in record.items() if key != "sources"}


@dataclass
class Derived:
    """The topology that `discover` derived: its variables with sources, and its engines.

    `fallback` holds each GID index and RoCE mode that the fleet sets, as `discover` would derive
    it. `deployment.env` keeps them beside `values`, so `overlay` gives the derived one once the
    fleet no longer sets it, without another `discover`.
    """

    values: dict[str, str] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)
    engines: list[dict[str, Any]] = field(default_factory=list)
    fallback: dict[str, str] = field(default_factory=dict)

    def put(self, env: Mapping[str, str], n: int, name: str, value: str, source: str) -> None:
        """Set engine `n`'s `name`, unless the fleet sets it."""
        variable = f"NARWHAL_NODE_{n}_{name}"
        if not given(env, n, name):
            self.values[variable] = value
            self.sources[variable] = source
        elif name in MEASURED:
            self.fallback[variable] = value

    def written(self) -> dict[str, str]:
        """Return the variables `deployment.env` holds of the topology: `values` and `fallback`."""
        return {**self.fallback, **self.values}

    def record(self) -> dict[str, Any]:
        """Return the topology as `discover` writes it to topology.json."""
        return {
            "engines": self.engines,
            "derived": dict(sorted(self.values.items())),
            "sources": dict(sorted(self.sources.items())),
        }

    def product(self) -> dict[str, Any]:
        """Return the topology as the run record keeps it: `product` of the record."""
        return product(self.record())


def derive(
    env: Mapping[str, str],
    machines: Sequence[Machine],
    engines: Sequence[Engine],
    *,
    node_variable: str | None = None,
) -> Derived:
    """Derive each engine's GPU IDs, ports, fabric interface and transport.

    A ucx_rdma engine also gets its HCA port, verbs device, GID index and RoCE mode. Nothing is
    derived for a variable that `env`, the fleet's variables, sets. `node_variable` names the
    variable that places an engine on its machine, which is set too where the fleet places no
    engine.
    """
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
        # The interface the fleet names chooses the HCA port it belongs to, where it has one.
        wanted = _value(env, n, "FABRIC_INTERFACE", "")
        port = interface_port(machine.observed, wanted) if wanted else None
        if rdma and not named and port is not None and port != hca:
            hca = port
            source = (
                f"discovery: the HCA port of {wanted}, the interface the fleet names, on "
                f"{machine.label}"
            )
        if rdma and named and (hca is None or named != f"{hca['device']}:{hca['port']}"):
            # The fleet names the HCA port: the verbs device, interface and GID are that
            # port's, and none is derived when the inspection lists no such port.
            hca = machine.port(named)
            source = f"discovery: the HCA port {named} the fleet names, on {machine.label}"
            interface, address, interface_source = (
                fabric_interface(machine.observed, machine.label, hca, f"the interface of {named}")
                if hca is not None
                else ("", "", "")
            )
        if interface:
            found.put(env, n, "FABRIC_INTERFACE", interface, interface_source)
        # The engine's address on its interface. Where the interface holds addresses of both
        # IP versions, this is the one of the default route's version, so `discover` asks
        # for no selection.
        chosen = _value({**merged, **found.values}, n, "FABRIC_INTERFACE", "")
        if node_variable is None and chosen:
            if chosen != interface or not address:
                # The interface the fleet names, by the default route's IP version.
                address = interface_address(machine.observed, chosen)
                interface_source = f"discovery: {chosen} on {machine.label}, {address}"
            if address:
                found.put(env, n, "IP", address, interface_source)
        if rdma and hca is not None:
            found.put(env, n, "TRANSFER_NET_DEVICES", f"{hca['device']}:{hca['port']}", source)
            if hca.get("verbs"):
                found.put(env, n, "TRANSFER_DEVICES", json.dumps([hca["verbs"]]), source)
            interface = _value({**merged, **found.values}, n, "FABRIC_INTERFACE", "")
            mode = roce(hca, interface)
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
