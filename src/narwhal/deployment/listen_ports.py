"""The ports a fleet on SSH hosts listens on, and `plan`'s check of what holds them.

`plan` reads each host once over SSH: its Docker daemon, which `supervision.check_docker_host`
judges, its TCP listeners, and its running containers. Each port the fleet will listen on must
be free, or held by a container the run recorded for the process that listens there, as on a
second run of a fleet that already serves. For any other holder, the problem names the
process, or the container when Docker publishes the port or a host-network container's
command or environment names it.
"""

from __future__ import annotations

import ipaddress
import json
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..observability.stack.start.services import (
    DEFAULT_GRAFANA_BIND_ADDRESS,
    DEFAULT_PROMETHEUS_LISTEN_ADDRESS,
    GRAFANA_PORT,
    StartupError,
    grafana_bind_host,
    parse_prometheus_listener,
)
from ..observability.stack.start.services import (
    Listener as StackListener,
)
from ..observability.stack.start.stack import RENDERER_PORT
from . import remote, run_record, supervision
from .discovery import value
from .hosts import SSH, Host
from .topology import default_ports

OPERATION = "check Docker and the fleet's ports"
# The engine's ports, with what listens there and the process the run records for it.
_ENGINE_PORTS = (
    ("ENGINE_PORT", "{role}'s HTTP server", "{role}"),
    ("KV_SIDE_CHANNEL_PORT", "{role}'s KV side channel", "{role}"),
    ("ATTEST_PORT", "engine {n}'s attestation sidecar", "sidecar-{n}"),
)
_WILDCARDS = {"", "*", "0.0.0.0", "::"}
# The host-network containers an unnamed holder may be, at most.
_CANDIDATES = 3

# One round trip: the Docker daemon's security options, the TCP listeners from `ss`, or from
# /proc where the host has no `ss`, and the running containers. Each comes back as a file.
SCRIPT = r"""set -u
d=$(mktemp -d) || exit 4
trap 'rm -rf "$d"' EXIT
docker info --format '{{json .SecurityOptions}}' > "$d/info" 2> "$d/info.err" < /dev/null
echo "$?" > "$d/info.status"
if command -v ss > /dev/null 2>&1; then
  ss -H -ltnp > "$d/listeners" 2> /dev/null
else
  cat /proc/net/tcp /proc/net/tcp6 > "$d/proc" 2> /dev/null
fi
if [ "$(cat "$d/info.status")" = 0 ]; then
  docker ps --no-trunc --format '{{json .}}' > "$d/containers" 2> /dev/null < /dev/null
  ids=$(docker ps --quiet --no-trunc --filter network=host 2> /dev/null < /dev/null)
  if [ -n "$ids" ]; then docker inspect $ids > "$d/inspect" 2> /dev/null < /dev/null; fi
fi
for f in "$d"/*; do
  printf 'narwhal-file %s %s\n' "${f##*/}" "$(base64 -w 0 < "$f")"
done
"""


@dataclass(frozen=True)
class Port:
    """A port the fleet listens on: where, what listens there, and the run record's name of
    that process. `address` is None where the process listens on every address."""

    number: int
    what: str
    process: str
    address: str | None = None
    # What the operator moves instead of stopping the holder.
    move: str = "another port or address"


@dataclass(frozen=True)
class Listener:
    """A TCP listener on a host, and its process where `ss` names it."""

    address: str
    port: int
    process: str = ""


def _origin(url: str) -> tuple[str | None, int] | None:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        return None
    return parsed.hostname, port


def wanted(env: Mapping[str, str], hosts: Sequence[Host]) -> dict[str, list[Port]]:
    """The ports each host's roles listen on, by host ID. A variable `plan` already refused
    adds no port."""
    found: dict[str, list[Port]] = {}
    for host in hosts:
        ports = found.setdefault(host.id, [])
        for role in host.roles:
            if role.startswith("engine-"):
                n = int(role.split("-")[1])
                defaults = default_ports(n)
                for field, what, process in _ENGINE_PORTS:
                    number = value(env, n, field, defaults[field])
                    if number.isdecimal():
                        ports.append(
                            Port(
                                int(number),
                                what.format(role=role, n=n),
                                process.format(role=role, n=n),
                            )
                        )
                continue
            url = {
                "router": "NARWHAL_ROUTER_URL",
                "standby-router": "NARWHAL_STANDBY_ROUTER_URL",
                "load-balancer": "NARWHAL_LOAD_BALANCER_URL",
                "witness": "NARWHAL_WITNESS_URL",
            }.get(role)
            origin = _origin(env.get(url, "")) if url else None
            if origin is not None:
                process = "router" if role.endswith("router") else role
                # The witness listens on every address at its port.
                address = None if role == "witness" else origin[0]
                ports.append(Port(origin[1], f"the {role.replace('-', ' ')}", process, address))
            if role == "router":
                ports.extend(_monitoring(env))
    return found


def _monitoring(env: Mapping[str, str]) -> list[Port]:
    """The monitoring stack's ports on the primary router's host."""
    try:
        prometheus = parse_prometheus_listener(
            env.get("NARWHAL_PROMETHEUS_LISTEN_ADDRESS", DEFAULT_PROMETHEUS_LISTEN_ADDRESS)
        )
        grafana = grafana_bind_host(
            env.get("NARWHAL_GRAFANA_BIND_ADDRESS", DEFAULT_GRAFANA_BIND_ADDRESS)
        )
    except StartupError:
        return []
    # The renderer listens on loopback where Grafana listens on every address, as the stack
    # gives it its address.
    renderer = StackListener(grafana, RENDERER_PORT).authority.rpartition(":")[0].strip("[]")
    fixed = f"another address; Grafana's port is {GRAFANA_PORT} and the renderer's {RENDERER_PORT}"
    return [
        Port(prometheus.port, "Prometheus", "monitoring", prometheus.host),
        Port(GRAFANA_PORT, "Grafana", "monitoring", grafana, fixed),
        Port(RENDERER_PORT, "Grafana's image renderer", "monitoring", renderer, fixed),
    ]


def recorded(record: Mapping[str, Any]) -> dict[str, dict[str, set[str]]]:
    """The containers the run recorded, by host ID and process name: each passed stage's
    processes, and the monitoring stack's containers."""
    found: dict[str, dict[str, set[str]]] = {}
    for entry in record.get("stages", {}).values():
        if entry.get("status") != run_record.PASSED:
            continue
        for process in entry.get("processes", []):
            if process.get("container_id") and process.get("host"):
                names = found.setdefault(str(process["host"]), {})
                names.setdefault(str(process["name"]), set()).add(str(process["container_id"]))
        stack = entry.get("products", {}).get("monitoring_identity")
        if isinstance(stack, dict) and stack.get("host"):
            names = found.setdefault(str(stack["host"]), {})
            names.setdefault("monitoring", set()).update(map(str, stack["containers"].values()))
    return found


def parse_ss(text: str) -> list[Listener]:
    """The listeners of `ss -H -ltnp`, with the first process `ss` names for each."""
    found = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[0] != "LISTEN":
            continue
        split = _address(fields[3])
        if split is None:
            continue
        users = re.search(r'\("([^"]*)",pid=(\d+)', line)
        process = f"process {users[1]} (PID {users[2]})" if users else ""
        found.append(Listener(split[0], split[1], process))
    return found


def parse_proc(text: str) -> list[Listener]:
    """The listeners of /proc/net/tcp and /proc/net/tcp6, which name no process."""
    found = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[3] != "0A" or ":" not in fields[1]:
            continue
        raw, _, port = fields[1].partition(":")
        try:
            packed = bytes.fromhex(raw)
            # Each 32-bit word is in the host's byte order, little-endian on these hosts.
            words = b"".join(packed[i : i + 4][::-1] for i in range(0, len(packed), 4))
            address = str(ipaddress.ip_address(words))
            found.append(Listener(address, int(port, 16)))
        except ValueError:
            continue
    return found


def _address(text: str) -> tuple[str, int] | None:
    host, separator, port = text.rpartition(":")
    if not separator or not port.isdecimal():
        return None
    return host.strip("[]").split("%", 1)[0], int(port)


def _overlaps(ours: str | None, theirs: str) -> bool:
    """Whether a listener on `theirs` keeps the fleet from listening on `ours`. Two different
    IP addresses do not overlap; a wildcard or a host name may."""
    if ours is None or ours.strip("[]") in _WILDCARDS or theirs in _WILDCARDS:
        return True
    try:
        return ipaddress.ip_address(ours.strip("[]")) == ipaddress.ip_address(theirs)
    except ValueError:
        return True


def _mentions(document: Mapping[str, Any], port: int) -> bool:
    config = document.get("Config") or {}
    words = [*(config.get("Entrypoint") or []), *(config.get("Cmd") or [])]
    words += config.get("Env") or []
    image = str(config.get("Image", ""))
    # Grafana listens on port 3000 unless its environment names another.
    grafana = re.match(r"(?:[^/]+/)?grafana/grafana[:@]", image) and port == GRAFANA_PORT
    if grafana and not any(str(word).startswith("GF_SERVER_HTTP_PORT=") for word in words):
        return True
    return any(re.search(rf"(?<![0-9]){port}(?![0-9])", str(word)) for word in words)


def _container(document: Mapping[str, Any]) -> str:
    name = str(document.get("Name") or document.get("Names") or "").lstrip("/") or "unnamed"
    image = str((document.get("Config") or {}).get("Image") or document.get("Image") or "")
    return f"container {name} ({image})"


def _holder(
    port: int,
    listeners: Sequence[Listener],
    containers: Sequence[Mapping[str, Any]],
    inspected: Sequence[Mapping[str, Any]],
) -> str:
    """What holds `port`: the process `ss` names, a container that publishes it or whose
    command or environment names it, else the host-network containers it may be."""
    named = sorted({listener.process for listener in listeners if listener.process})
    if named:
        return ", ".join(named)
    published = [
        _container(c) for c in containers if re.search(rf":{port}->", str(c.get("Ports", "")))
    ]
    if published:
        return ", ".join(published)
    mentioned = [_container(d) for d in inspected if _mentions(d, port)]
    if mentioned:
        return ", ".join(mentioned)
    if inspected:
        candidates = ", ".join(_container(d) for d in inspected[:_CANDIDATES])
        more = len(inspected) - _CANDIDATES
        return (
            "a process the SSH user cannot name, perhaps one of the host-network containers "
            + candidates
            + (f" and {more} more" if more > 0 else "")
        )
    return "a process the SSH user cannot name; run ss -ltnp as root on the host to find it"


def check_host(
    ssh: SSH, host: Host, ports: Sequence[Port], own: Mapping[str, set[str]]
) -> list[str]:
    """What keeps `host` from running the fleet: its Docker daemon's problems, then each port
    the fleet listens on that another process holds. `own` holds the run's recorded
    containers on the host, by process name."""
    files = remote.files(ssh.run(host, "access", OPERATION, SCRIPT))

    def text(name: str) -> str:
        return files.get(name, b"").decode(errors="replace")

    status = int(text("info.status").strip() or 1)
    info = subprocess.CompletedProcess(["docker", "info"], status, text("info"), text("info.err"))

    def answered(
        argv: Sequence[str], *, input: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return info

    problems = supervision.check_docker_host(answered)
    listeners = parse_ss(text("listeners")) if "listeners" in files else parse_proc(text("proc"))
    containers = [json.loads(line) for line in text("containers").splitlines() if line.strip()]
    running = {str(c.get("ID", "")) for c in containers}
    inspected = json.loads(text("inspect") or "[]")
    for port in ports:
        held = [
            listener
            for listener in listeners
            if listener.port == port.number and _overlaps(port.address, listener.address)
        ]
        if not held:
            continue
        mine = own.get(port.process, set())
        if any(cid.startswith(recorded) for cid in running for recorded in mine if recorded):
            continue
        others = [
            d
            for d in inspected
            if not any(str(d.get("Id", "")).startswith(r) for ids in own.values() for r in ids)
        ]
        holder = _holder(port.number, held, containers, others)
        problems.append(
            f"port {port.number}, where {port.what} will listen, is held by {holder}; stop it, "
            f"or give {port.what} {port.move}"
        )
    return problems


def recorded_in(directory: Path) -> dict[str, dict[str, set[str]]]:
    """`recorded` of the run directory's record, or nothing before its first run."""
    if not (directory / run_record.RECORD).is_file():
        return {}
    return recorded(run_record.read(directory))
