"""Engine nodes: where each role runs, the risk of losing a node, and node inspection scripts."""

from __future__ import annotations

import json
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import remote
from ..capacity import fabric
from ..launch_engine.accelerators import HCA_COUNTERS_MISSING
from ..pipeline import run_record
from ..pipeline.run_record import PASSED, key
from ..pipeline.runner import (
    Interrupted,
)
from ..provision import discovery
from ..spec import topology
from ..spec.hosts import HOST_CAUSE
from ..spec.inputs import node_number
from ..spec.role_env import (
    read_environment,
)
from ..spec.topology import SERVING_ENGINES, node_not_ready
from .inputs import (
    engine_nodes,
)
from .inputs import inputs as inputs


class NodeLost(Interrupted):
    """Work pinned to a node that is not Ready, which cannot run or report there.

    The attempt is recorded interrupted, so the fleet retries instead of stalling.
    """


ENGINES_STOPPED = "engines stopped for discovery; the fleet is not serving"


ENGINES_STOPPED_FILE = "engines-stopped.json"


STALE_INVENTORY_FILE = "stale-inventory.json"


TOPOLOGY_ENV = "topology.env"


def engines_stopped_at(directory: Path) -> float | None:
    """Return when a `discover` attempt last stopped the fleet's engines, or None.

    The time is in seconds since the epoch, as the run record counts them.
    """
    found = []
    for marker in (directory / "stages" / "discover").glob(f"attempt-*/{ENGINES_STOPPED_FILE}"):
        try:
            wall = read_json(marker).get("wall")
            found.append(float(wall) if wall is not None else marker.stat().st_mtime)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return max(found, default=None)


def stale_inventory(directory: Path) -> dict[str, Any] | None:
    """Return what `discover` last recorded of a stale node inventory, or None."""
    try:
        found = read_json(directory / STALE_INVENTORY_FILE)
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


class EnginesStopped(remote.StepFailed):
    """`discover` failed after it stopped the fleet's engines.

    They stay stopped until a pass gets past `discover`.
    """

    def __init__(self, error: BaseException) -> None:
        if isinstance(error, remote.StepFailed):
            self.host, self.context = error.host, dict(error.context)
        else:
            self.host, self.context = "cluster", {"host": "cluster", "exit_status": 4}
        RuntimeError.__init__(self, f"{error}; {ENGINES_STOPPED}")


# Each listening TCP port in hex, as /proc/net/tcp shows it, then a line that ends the list.
LISTENING = "narwhal-port-in-use"


LISTENING_DONE = "narwhal-ports-read"


LISTENING_SCRIPT = (
    "cat /proc/net/tcp /proc/net/tcp6 2>/dev/null | while read -r _ local _ state _; do\n"
    f'  if [ "$state" = 0A ]; then echo "{LISTENING} ${{local##*:}}"; fi\n'
    "done\n"
    f"echo {LISTENING_DONE}\n"
)


PROBE_TOOLS = (("ip", "iproute2"), ("tr", "coreutils"), ("cat", "coreutils"))


def interface_script(image: str, hca_ports: Sequence[str] = ()) -> str:
    """Return the interface probe's script.

    Each `narwhal-hca <hca>:<port> <reading>` line holds the counter, `HCA_COUNTERS_MISSING` for a
    port without the counter file, or the reason `cat` could not read it.
    """
    checks = ""
    for tool, package in PROBE_TOOLS:
        missing = shlex.quote(
            f"{HOST_CAUSE}the narwhal-host image {image or '(unset)'} has no {tool}; build it "
            f"with the {package} package"
        )
        checks += f"command -v {tool} > /dev/null 2>&1 || {{ echo {missing} >&2; exit 1; }}\n"
    counters = ""
    for entry in hca_ports:
        device, _, port = entry.partition(":")
        folder = f"/sys/class/infiniband/{device}/ports/{port or 1}"
        path = shlex.quote(f"{folder}/counters/port_xmit_data")
        name = shlex.quote(entry)
        counters += (
            f"if [ -d {shlex.quote(folder)} ] && [ ! -e {path} ]; then "
            f"reading={HCA_COUNTERS_MISSING}\n"
            f"elif reading=$(cat {path} 2>&1); then :; fi\n"
            f"printf 'narwhal-hca %s %s\\n' {name} \"$(printf '%s' \"$reading\" | tr -d '\\n')\"\n"
        )
    return checks + topology.NODE_PROBE + counters + LISTENING_SCRIPT


def hca_readings(output: str) -> dict[str, str | None]:
    """Return each HCA port the interface probe read.

    The value is None for a counter that read as a number, otherwise what the probe printed.
    """
    found: dict[str, str | None] = {}
    for line in output.splitlines():
        if not line.startswith("narwhal-hca "):
            continue
        _, port, reading = [*line.split(" ", 2), "", ""][:3]
        reading = reading.strip()
        found[port] = None if reading.isdigit() else reading or "the counter read as empty"
    return found


PUBLISHED = """import shutil, sys
from pathlib import Path
from narwhal.deployment.attestation_contract.capture import published_attempt
shutil.copytree(published_attempt(Path(sys.argv[1])), sys.argv[2])
"""


def node_loss_risks(nodes: Mapping[str, str]) -> list[str]:
    """Return, for each node whose loss leaves fewer than SERVING_ENGINES engines, what it leaves.

    The engines are the engine roles in `nodes`, counted on the other nodes.
    """
    held: dict[str, list[str]] = {}
    for role, node in nodes.items():
        held.setdefault(node, []).append(role)
    risks = []
    for node, roles in sorted(held.items()):
        left = len(nodes) - len(roles)
        if left < SERVING_ENGINES:
            engines = "engine" if left == 1 else "engines"
            risks.append(f"losing node {node} ({', '.join(roles)}) leaves {left} {engines}")
    return risks


def placement_roles(nodes: Mapping[str, str]) -> dict[str, str]:
    """Return the role discovery starts each engine role of `nodes` in."""
    grouped: dict[str, list[str]] = {}
    for role, node in nodes.items():
        grouped.setdefault(node, []).append(f"n{node_number(role)}")
    started = discovery.start_roles(list(grouped.values()))
    return {f"engine-{iid[1:]}": role for iid, role in started.items()}


def role_loss_risks(nodes: Mapping[str, str], roles: Mapping[str, str] | None = None) -> list[str]:
    """Return, for each node that holds every engine starting in some role, what losing it leaves.

    The other nodes must keep SERVING_ENGINES engines.
    """
    started = dict(roles) if roles else placement_roles(nodes)
    held: dict[str, list[str]] = {}
    for role, node in nodes.items():
        held.setdefault(node, []).append(role)
    risks = []
    for node, engines in sorted(held.items()):
        if len(nodes) - len(engines) < SERVING_ENGINES:
            continue
        gone = [
            kind
            for kind in sorted(set(started.values()))
            if all(nodes.get(engine) == node for engine, role in started.items() if role == kind)
        ]
        if gone:
            risks.append(
                f"losing node {node} ({', '.join(engines)}) leaves no engine that starts as "
                f"{' or '.join(gone)}"
            )
    return risks


def node_loss_note(nodes: Mapping[str, str], roles: Mapping[str, str] | None = None) -> str:
    """Return how a node loss can stop the fleet with its engines on `nodes`, or "" when it cannot.

    `roles` gives the roles the fleet file starts the engines in, or None.
    """
    notes = []
    if risks := node_loss_risks(nodes):
        notes.append(
            f"a node loss can stop serving: {'; '.join(risks)}, and the routers need "
            f"{SERVING_ENGINES}, one prefill and one decode. Keep at least {SERVING_ENGINES} "
            "engines off any one node"
        )
    if gaps := role_loss_risks(nodes, roles):
        notes.append(
            f"a node loss can leave a role empty: {'; '.join(gaps)}. The routers serve again "
            "once engine monitoring moves an engine into that role, which an engine backend "
            "with fixed roles cannot do"
        )
    return "; ".join(notes)


def pointer(key: str) -> str:
    """`key` as one JSON Pointer reference token."""
    return key.replace("~", "~0").replace("/", "~1")


def recorded_topology(directory: Path) -> dict[str, str]:
    """Return the variables the last passed `discover` of the run directory derived, or none."""
    try:
        entry = run_record.read(directory)["stages"].get(key("discover", ""))
        if entry is None or entry["status"] != PASSED:
            return {}
        return read_environment(directory / entry["directory"] / "config" / TOPOLOGY_ENV)
    except (OSError, ValueError, KeyError):
        return {}


def recorded_engine_nodes(directory: Path) -> dict[str, str]:
    """Return each engine role and its node, as the last passed `discover` derived them, or none."""
    return engine_nodes(recorded_topology(directory))


@dataclass(frozen=True)
class EngineNodes:
    """Each engine role's node, and why each of those nodes that is not Ready is not."""

    nodes: dict[str, str]
    lost: dict[str, str]
    roles: dict[str, str] = field(default_factory=dict)

    @classmethod
    def read(
        cls,
        get: Callable[[str], Mapping[str, Any] | None],
        env: Mapping[str, str],
        roles: Mapping[str, str] | None = None,
    ) -> EngineNodes:
        """Return the engine nodes of `env`, each read once with `get`."""
        nodes = engine_nodes(env)
        lost = {}
        for name in sorted(set(nodes.values())):
            if why := node_not_ready(get(name)):
                lost[name] = why
        return cls(nodes, lost, dict(roles or {}))

    def rows(self) -> list[dict[str, Any]]:
        """One entry per engine for the deployment status: its iid, node and readiness."""
        return [
            {"iid": f"n{node_number(role)}", "node": node, "ready": node not in self.lost}
            for role, node in self.nodes.items()
        ]

    def condition(self) -> tuple[bool, str, str]:
        """Return the fleet's EngineNodesReady condition: its status, reason and message."""
        if not self.lost:
            message = "every engine node is Ready"
            if note := node_loss_note(self.nodes, self.roles or None):
                message += f"; {note}"
            return True, "NodesReady", message
        parts = []
        for name, why in self.lost.items():
            engines = ", ".join(
                f"{role} ({self.roles[role]})" if role in self.roles else role
                for role, node in self.nodes.items()
                if node == name
            )
            parts.append(f"node {name} {why}, with {engines}")
        left = sum(node not in self.lost for node in self.nodes.values())
        counts = f"{left} of {len(self.nodes)} engines are on Ready nodes"
        started = [
            (role, [engine for engine in self.nodes if self.roles.get(engine) == role])
            for role in sorted(set(self.roles.values()))
        ]
        if started:
            kept = ", ".join(
                f"{role} {sum(self.nodes[e] not in self.lost for e in engines)} of {len(engines)}"
                for role, engines in started
            )
            counts += f" (in the roles the fleet file starts them in: {kept})"
        return (
            False,
            "NodeNotReady",
            f"{'; '.join(parts)}. {counts}, and the routers serve while {SERVING_ENGINES} "
            "remain, one prefill and one decode. An engine pod stays on its node: Kubernetes "
            "makes no other while the node may still run it, and the engine serves again when "
            "its node returns",
        )


def read_json(path: Path) -> Any:
    return json.loads(path.read_text())


def held_hca(rdma: fabric.Rdma | None, roles: Sequence[str]) -> str:
    """Return the lines a fabric sample's Job runs first, on RDMA.

    The HCA the RDMA device plugin allocated to the Job must be the one `ib_write_bw -d` names.
    """
    if rdma is None:
        return ""
    return (
        f"want={shlex.quote(rdma.device)}\n"
        f"roles={shlex.quote(', '.join(roles))}\n"
        "set -- /dev/infiniband/uverbs*\n"
        'if [ "$#" -ne 1 ] || [ ! -e "$1" ]; then\n'
        '  echo "narwhal-host: the Job holds no single RDMA verbs device under '
        '/dev/infiniband" >&2\n'
        "  exit 1\n"
        "fi\n"
        'held=$(cat "/sys/class/infiniband_verbs/${1##*/}/ibdev")\n'
        'if [ "$held" != "$want" ]; then\n'
        '  echo "narwhal-host: the RDMA device plugin allocated HCA $held to this Job, and $roles '
        "send KV through $want; give the fleet an RDMA resource that holds only $want on this "
        'node, which the engine pods and the fabric Jobs share" >&2\n'
        "  exit 1\n"
        "fi\n"
    )
