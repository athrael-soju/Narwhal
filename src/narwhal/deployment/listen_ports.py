"""The ports a fleet on SSH hosts listens on, and `plan`'s check of each host.

`plan` reads each host once over SSH: its Docker daemon, which `supervision.check_docker_host`
judges, its TCP listeners and its running containers. Each port the fleet will listen on must
be free, or held by the run's own container of the process that listens there. That is one the
run recorded, or one a failed or interrupted stage started, found as `down` finds it. For any
other holder, the problem names the process, or the container when Docker publishes the port
or the command or environment of a host-network container names it.

The same round trip reads what a stage needs of the host, and the stage fails without it: the
addresses the host holds and the names it resolves, each engine's checkpoint directory when no
model source stages it, each engine image the release does not pull, and the local port range
that each ucx_tcp engine's UCX TCP port range must keep clear of.
"""

from __future__ import annotations

import ipaddress
import json
import re
import shlex
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..observability.stack.artifacts import STATE
from ..observability.stack.make_targets import DEFAULT_FLEET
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
from ..observability.stack.start.stack import (
    PROJECT_LABEL,
    RENDERER_PORT,
    WORKING_DIR_LABEL,
    project_name,
)
from ..runtime.witness import SIGNATURE_WINDOW_S
from . import images, remote, run_record, supervision
from .discovery import value
from .fabric import TEST_PORT
from .hosts import SSH, Host
from .model_fetch import SOURCE_ENV
from .topology import default_ports

OPERATION = "check Docker, the fleet's ports and what its stages need"
# The engine's ports, with what listens there and the process the run records for it.
_ENGINE_PORTS = (
    ("ENGINE_PORT", "{role}'s HTTP server", "{role}"),
    ("KV_SIDE_CHANNEL_PORT", "{role}'s KV side channel", "{role}"),
    ("ATTEST_PORT", "engine {n}'s attestation sidecar", "sidecar-{n}"),
)
_WILDCARDS = {"", "*", "0.0.0.0", "::"}
# An engine image pinned by ID or registry digest, as `deploy.inputs` requires it.
_IMAGE = re.compile(r"(?:sha256:|[^\s]+@sha256:)[0-9a-f]{64}")
# The addresses of a host a problem lists, at most.
_LISTED = 6
# The host-network containers an unnamed holder may be, at most.
_CANDIDATES = 3
# The label of an engine container, which holds its launch directory's ownership token, and that
# token as the launch directory's `docker-owner.json` holds it.
_LAUNCH_LABEL = "io.narwhal.launch"
_OWNER = re.compile(r'"label": "([0-9a-f]{32})"')

# One round trip: the Docker daemon's security options, the TCP listeners from `ss`, or from
# /proc where the host has no `ss`, the control group of each process `ss` names, which holds
# its container's ID, the running containers, the addresses the host holds, from `ip` or
# `hostname -I`, the local port range outgoing connections take their source ports from, with
# the ports reserved from it, and the host's wall clock. Each comes back as a file. `script`
# adds what a host is asked besides, before the files are printed.
_READ = r"""set -u
d=$(mktemp -d) || exit 4
trap 'rm -rf "$d"' EXIT
docker info --format '{{json .SecurityOptions}}' > "$d/info" 2> "$d/info.err" < /dev/null
echo "$?" > "$d/info.status"
if command -v ss > /dev/null 2>&1; then
  ss -H -ltnp > "$d/listeners" 2> /dev/null
  for pid in $(grep -o 'pid=[0-9]*' "$d/listeners" | cut -d = -f 2 | sort -u); do
    printf '%s %s\n' "$pid" "$(tr '\n' ' ' < "/proc/$pid/cgroup" 2> /dev/null)"
  done > "$d/cgroups" 2> /dev/null
else
  cat /proc/net/tcp /proc/net/tcp6 > "$d/proc" 2> /dev/null
fi
if [ "$(cat "$d/info.status")" = 0 ]; then
  docker ps --no-trunc --format '{{json .}}' > "$d/containers" 2> /dev/null < /dev/null
  ids=$(docker ps --quiet --no-trunc --filter network=host 2> /dev/null < /dev/null)
  if [ -n "$ids" ]; then docker inspect $ids > "$d/inspect" 2> /dev/null < /dev/null; fi
fi
if command -v ip > /dev/null 2>&1; then
  ip -o addr show > "$d/addresses" 2> /dev/null
else
  hostname -I > "$d/addresses" 2> /dev/null
fi
cat /proc/sys/net/ipv4/ip_local_port_range > "$d/ephemeral" 2> /dev/null
cat /proc/sys/net/ipv4/ip_local_reserved_ports > "$d/reserved" 2> /dev/null
date +%s.%N > "$d/clock" 2> /dev/null
"""
_PRINT = r"""for f in "$d"/*; do
  printf 'narwhal-file %s %s\n' "${f##*/}" "$(base64 -w 0 < "$f")"
done
"""
SCRIPT = _READ + _PRINT


@dataclass(frozen=True)
class Port:
    """A port the fleet listens on, and what listens there.

    The fields give where the port is and the run record's name of its process. `address` is
    None where the process listens on every address.
    """

    number: int
    what: str
    process: str
    address: str | None = None
    # What the operator moves instead of stopping the holder.
    move: str = "another port or address"
    # The variable that sets the address the process binds, which its host must hold; None
    # where the process listens on every address, or on one that follows another's.
    binds: str | None = None


@dataclass(frozen=True)
class Listener:
    """A TCP listener on a host, and its process where `ss` names it."""

    address: str
    port: int
    process: str = ""
    # The first process `ss` names for the listener, where it names one.
    pid: int | None = None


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
    """Return the ports each host's roles listen on, by host ID.

    A variable `plan` already refused adds no port.
    """
    found: dict[str, list[Port]] = {}
    engine_hosts = [host for host in hosts if any(r.startswith("engine-") for r in host.roles)]
    # Fabric qualification samples every directed edge between engine hosts, with a listener
    # on the test port of each. A fleet on one engine host has no edge.
    test_port = env.get(TEST_PORT, "") if len(engine_hosts) > 1 else ""
    for host in hosts:
        ports = found.setdefault(host.id, [])
        if host in engine_hosts and test_port.isdecimal():
            ports.append(
                Port(
                    int(test_port),
                    "fabric qualification's test listener",
                    "",
                    move=f"another port, with {TEST_PORT}",
                )
            )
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
                ports.append(
                    Port(
                        origin[1],
                        f"the {role.replace('-', ' ')}",
                        process,
                        address,
                        binds=None if role == "witness" else url,
                    )
                )
            if role == "router":
                ports.extend(_monitoring(env))
    return found


def _monitoring(env: Mapping[str, str]) -> list[Port]:
    """Return the monitoring stack's ports on the primary router's host."""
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
        Port(
            prometheus.port,
            "Prometheus",
            "monitoring",
            prometheus.host,
            binds="NARWHAL_PROMETHEUS_LISTEN_ADDRESS",
        ),
        Port(
            GRAFANA_PORT,
            "Grafana",
            "monitoring",
            grafana,
            fixed,
            binds="NARWHAL_GRAFANA_BIND_ADDRESS",
        ),
        Port(RENDERER_PORT, "Grafana's image renderer", "monitoring", renderer, fixed),
    ]


@dataclass(frozen=True)
class Asked:
    """What `plan` asks one host besides its Docker daemon, listeners and addresses.

    `names` are the host names its processes bind, which the host must resolve.
    `directories` are the checkpoint directories no model source stages, each with the engines
    that serve it, and `images` the engine images the release does not pull, each with the
    engines that run it. `run` is the run's ID, empty before its first run, and `launches` the
    engines whose launch directories' ownership tokens the host gives. `stack` says whether the
    run reached its `monitoring` stage, and `project` names the Compose project of the
    monitoring stack on the primary router's host.
    """

    names: tuple[str, ...] = ()
    directories: tuple[tuple[str, tuple[str, ...]], ...] = field(default=())
    images: tuple[tuple[str, tuple[str, ...]], ...] = field(default=())
    run: str = ""
    launches: tuple[str, ...] = ()
    stack: bool = False
    project: str = ""


def _is_address(text: str) -> bool:
    try:
        ipaddress.ip_address(text.strip("[]"))
    except ValueError:
        return False
    return True


def asked(
    env: Mapping[str, str],
    host: Host,
    ports: Sequence[Port],
    pulled: Sequence[str] | None = (),
    run: str = "",
    stack: bool = False,
) -> Asked:
    """Return what `plan` asks `host`, from the ports of its roles and its engines' settings.

    A checkpoint directory is asked about unless a model source stages it. `pulled` holds the
    engine images the `images` stage pulls on the host, which may be absent until then. None means
    that nothing tells which images those are, so `asked` asks about no image. `run` is the run's
    ID, whose engine launch directories the host is asked about, and `stack` says whether the run
    reached its `monitoring` stage.
    """
    staged = bool(env.get(SOURCE_ENV))
    names = [
        port.address
        for port in ports
        if port.binds and port.address and port.address not in _WILDCARDS
        if not _is_address(port.address)
    ]
    directories: dict[str, list[str]] = {}
    images: dict[str, list[str]] = {}
    for role in host.roles:
        if not role.startswith("engine-"):
            continue
        node = int(role.split("-")[1])
        directory = value(env, node, "MODEL_DIR")
        if directory.startswith("/") and not staged:
            directories.setdefault(directory, []).append(role)
        image = value(env, node, "ENGINE_IMAGE")
        if pulled is not None and _IMAGE.fullmatch(image) and image not in pulled:
            images.setdefault(image, []).append(role)
    engines = tuple(role for role in host.roles if role.startswith("engine-"))
    fleet = env.get("NARWHAL_FLEET_NAME") or DEFAULT_FLEET
    return Asked(
        tuple(dict.fromkeys(names)),
        tuple((path, tuple(roles)) for path, roles in directories.items()),
        tuple((image, tuple(roles)) for image, roles in images.items()),
        run,
        engines if run else (),
        stack and bool(run),
        project_name(fleet) if "router" in host.roles else "",
    )


def script(asks: Asked) -> str:
    """Return the round trip's script for a host that is asked `asks`.

    Each name's answer is `getent ahosts` and its status, each directory's is `absent`,
    `empty` or `present`, and each image's the status of `docker image inspect`. Each engine of
    `launches` gives the `docker-owner.json` of each of its launch directories.
    """
    lines = []
    for role in asks.launches:
        where = f"{images.remote_dir(asks.run)}/{images.launches(asks.run, role)}"
        lines.append(
            f"cat {shlex.quote(where)}/attempt-*/launch/docker-owner.json "
            f'> "$d/launch.{role}" 2> /dev/null'
        )
    for index, name in enumerate(asks.names):
        lines.append(
            f'getent ahosts {shlex.quote(name)} > "$d/name.{index}" 2> /dev/null\n'
            f'echo "$?" > "$d/name.{index}.status"'
        )
    for index, (path, _) in enumerate(asks.directories):
        quoted = shlex.quote(path)
        lines.append(
            f"if [ ! -d {quoted} ]; then echo absent\n"
            f'elif [ -z "$(ls -A {quoted} 2> /dev/null | head -n 1)" ]; then echo empty\n'
            f'else echo present; fi > "$d/directory.{index}"'
        )
    if asks.images:
        lines.append('if [ "$(cat "$d/info.status")" = 0 ]; then')
        for index, (image, _) in enumerate(asks.images):
            lines.append(
                f"  docker image inspect {shlex.quote(image)} > /dev/null 2>&1 < /dev/null\n"
                f'  echo "$?" > "$d/image.{index}"'
            )
        lines.append("fi")
    return _READ + "".join(line + "\n" for line in lines) + _PRINT


def recorded(record: Mapping[str, Any]) -> dict[str, dict[str, set[str]]]:
    """Return the containers the run recorded, by host ID and process name.

    They are each passed stage's processes and the monitoring stack's containers.
    """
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


def started(
    containers: Sequence[Mapping[str, Any]],
    run: str,
    tokens: Mapping[str, set[str]],
    stack: bool = False,
) -> dict[str, set[str]]:
    """Return the running containers that the run's stages started, by process name.

    They are found as `down` finds them, recorded or not. A router, witness, sidecar or HAProxy
    container is named `narwhal-<run>-<process>` and carries the run's label. An engine's carries
    the ownership token of one of its launch directories, which `tokens` holds by engine. With
    `stack`, a container that Compose started from the run's monitoring state directory is too.
    """
    found: dict[str, set[str]] = {}
    if not run:
        return found
    prefix = f"narwhal-{run}-"
    state = _state(run)
    for container in containers:
        labels = _labels(container)
        cid = str(container.get("ID", ""))
        if labels.get(supervision.RUN_LABEL) == run:
            for listed in str(container.get("Names") or "").split(","):
                name = listed.strip().lstrip("/")
                process = name.removeprefix(prefix)
                if name.startswith(prefix) and supervision.NAME.fullmatch(process):
                    found.setdefault(process, set()).add(cid)
        for role, owned in tokens.items():
            if labels.get(_LAUNCH_LABEL) in owned:
                found.setdefault(role, set()).add(cid)
        if stack and labels.get(WORKING_DIR_LABEL, "").rstrip("/").endswith(state):
            found.setdefault("monitoring", set()).add(cid)
    return found


def _labels(container: Mapping[str, Any]) -> dict[str, str]:
    """Return a container's labels, as `docker ps` lists them."""
    return dict(part.partition("=")[::2] for part in str(container.get("Labels") or "").split(","))


def _state(run: str) -> str:
    """Return the end of the path of the run's monitoring state directory on a host."""
    return f"/{images.remote_dir(run)}/{STATE.as_posix()}"


def shared_project(containers: Sequence[Mapping[str, Any]], project: str, run: str) -> list[str]:
    """Return a problem when another monitoring stack runs as the Compose project `project`.

    The monitoring stage starts the stack under that project, so Compose would take over the other
    stack's containers and volumes. A stack that Compose started from the run's own state
    directory is the run's. Fleets that leave out `spec.ssh.monitoring.fleetName` share one name.
    """
    for container in containers:
        labels = _labels(container)
        where = labels.get(WORKING_DIR_LABEL, "").rstrip("/")
        if labels.get(PROJECT_LABEL) != project or (run and where.endswith(_state(run))):
            continue
        return [
            f"the Compose project {project} runs a monitoring stack from {where or 'elsewhere'}, "
            "which is not this run's, and the monitoring stage would take over its containers "
            "and volumes; give spec.ssh.monitoring.fleetName a name that no other fleet on this "
            f"host uses, or remove that stack with docker compose -p {project} rm --stop --force"
        ]
    return []


def parse_ss(text: str) -> list[Listener]:
    """Return the listeners of `ss -H -ltnp`, with the first process `ss` names for each."""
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
        found.append(Listener(split[0], split[1], process, int(users[2]) if users else None))
    return found


_CONTAINER_ID = re.compile(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])")


def parse_cgroups(text: str) -> dict[int, str]:
    """Return the container each listed process runs in, by PID.

    The value is the container's ID from the process's control group. A process of the host
    itself has none.
    """
    found = {}
    for line in text.splitlines():
        pid, _, groups = line.partition(" ")
        if pid.isdecimal() and groups.strip():
            match = _CONTAINER_ID.search(groups)
            found[int(pid)] = match[0] if match else ""
    return found


def clashes(ports: Sequence[Port]) -> list[str]:
    """Return the ports of one host that two of the fleet's own processes would both listen on.

    Each process runs on the host's network, so the second to start could not bind.
    """
    found = []
    for index, first in enumerate(ports):
        for second in ports[index + 1 :]:
            same = (first.what, first.process) == (second.what, second.process)
            if first.number != second.number or same:
                continue
            if _overlaps(first.address, second.address or "*"):
                found.append(
                    f"port {first.number}: {first.what} and {second.what} would both listen "
                    f"on it on this host; give one of them {second.move}"
                )
    return found


def _ours(
    port: Port,
    held: Sequence[Listener],
    mine: set[str],
    containers: Sequence[Mapping[str, Any]],
    owners: Mapping[int, str],
) -> bool:
    """Return whether the run's own container of `port.process` holds the port.

    `mine` holds the run's recorded container IDs. A running container of `mine` holds the port
    when it publishes the port or runs the process that listens on it. It does not when every
    listener's process is known and none runs in such a container: the fleet moved the port onto
    one another process holds. Where `ss` names no process, as for a user who is not root, a
    running container of `mine` gets the benefit of the doubt.
    """

    def recorded(cid: str) -> bool:
        return any(cid.startswith(found) for found in mine if found)

    running = [c for c in containers if recorded(str(c.get("ID", "")))]
    if not running:
        return False
    if any(re.search(rf":{port.number}->", str(c.get("Ports", ""))) for c in running):
        return True
    known = [
        owners[listener.pid]
        for listener in held
        if listener.pid is not None and listener.pid in owners
    ]
    if any(cid and recorded(cid) for cid in known):
        return True
    return len(known) < len(held)


def parse_proc(text: str) -> list[Listener]:
    """Return the listeners of /proc/net/tcp and /proc/net/tcp6, which name no process."""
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
    """Return whether a listener on `theirs` keeps the fleet from listening on `ours`.

    Two different IP addresses do not overlap. A wildcard or a host name may.
    """
    if ours is None or ours.strip("[]") in _WILDCARDS or theirs in _WILDCARDS:
        return True
    try:
        mine, held = ipaddress.ip_address(ours.strip("[]")), ipaddress.ip_address(theirs)
    except ValueError:
        return True
    # A listener on an IPv4-mapped address holds the IPv4 address.
    return (getattr(mine, "ipv4_mapped", None) or mine) == (
        getattr(held, "ipv4_mapped", None) or held
    )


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
    """Return what holds `port`.

    That is the process `ss` names, a container that publishes it or whose command or
    environment names it, else the host-network containers it may be.
    """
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


def parse_addresses(text: str) -> set[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Return the addresses a host holds, from `ip -o addr show` or `hostname -I`."""
    words = re.findall(r"\binet6? ([0-9A-Fa-f:.]+)", text) or text.split()
    found = set()
    for word in words:
        try:
            found.add(ipaddress.ip_address(word.split("%", 1)[0]))
        except ValueError:
            continue
    return found


def _resolved(text: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Return the addresses `getent ahosts` gave a name."""
    found = []
    for line in text.splitlines():
        try:
            address = ipaddress.ip_address(line.split()[0].split("%", 1)[0])
        except (IndexError, ValueError):
            continue
        if address not in found:
            found.append(address)
    return found


def _held(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    held: set[ipaddress.IPv4Address | ipaddress.IPv6Address],
) -> bool:
    # Linux answers every address of 127.0.0.0/8 on the loopback interface.
    return address in held or (address.version == 4 and address.is_loopback)


def _listed(held: set[ipaddress.IPv4Address | ipaddress.IPv6Address]) -> str:
    shown = sorted((a for a in held if not a.is_link_local), key=lambda a: (a.version, a))
    more = len(shown) - _LISTED
    return ", ".join(map(str, shown[:_LISTED])) + (f" and {more} more" if more > 0 else "")


def _unheld(
    port: Port,
    held: set[ipaddress.IPv4Address | ipaddress.IPv6Address],
    names: Mapping[str, list[ipaddress.IPv4Address | ipaddress.IPv6Address]],
) -> str | None:
    """Return why the host cannot bind the address `port` listens on.

    Return None when it can, or when the host gave no answer to judge by.
    """
    bind = (port.address or "").strip("[]")
    if not port.binds or bind in _WILDCARDS or not held:
        return None
    fix = f"set {port.binds} to one of them"
    if port.process == "monitoring":
        fix += ", or to 0.0.0.0 for every address"
    if _is_address(bind):
        if _held(ipaddress.ip_address(bind), held):
            return None
        return (
            f"{port.what} will listen on {bind}, an address this host does not hold; it holds "
            f"{_listed(held)}, so {fix}"
        )
    resolved = names.get(bind)
    if resolved is None:
        return None
    if not resolved:
        return (
            f"{port.what} will listen on {bind}, a name this host cannot resolve; it holds "
            f"{_listed(held)}, so {fix}, or add the name to the host's /etc/hosts"
        )
    if any(_held(address, held) for address in resolved):
        return None
    return (
        f"{port.what} will listen on {bind}, which this host resolves to "
        f"{', '.join(map(str, resolved[:_LISTED]))}, no address it holds; it holds "
        f"{_listed(held)}, so {fix}"
    )


def _roles(roles: Sequence[str]) -> str:
    return roles[0] if len(roles) == 1 else ", ".join(roles[:-1]) + f" and {roles[-1]}"


@dataclass(frozen=True)
class Checked:
    """What `plan` found on one host: its problems, and whether its Docker daemon answered.

    No step in the host image can run there without the daemon. `local` holds the ports outgoing
    connections take their source ports from, which is empty where the host did not say.
    `offset` bounds how far the host's wall clock runs ahead of this workstation's, in seconds,
    and is None where the host gave no time.
    """

    problems: list[str]
    docker: bool
    local: frozenset[int] = frozenset()
    offset: tuple[float, float] | None = None


def clock_offset(text: str, sent: float, answered: float) -> tuple[float, float] | None:
    """Return the bounds of a host's clock offset from its `date +%s.%N` output.

    The host read its clock between `sent` and `answered` on this workstation's clock. A `date`
    without `%N` gives whole seconds. The result is None for output that holds no time.
    """
    whole, _, fraction = text.strip().partition(".")
    if not whole.isdecimal():
        return None
    if fraction.isdecimal():
        low = high = float(f"{whole}.{fraction}")
    else:
        low, high = float(whole), float(whole) + 1
    return low - answered, high - sent


def clock_problems(
    hosts: Sequence[Host], offsets: Mapping[str, tuple[float, float] | None]
) -> dict[str, str]:
    """Return, by router host, a clock too far from the witness host's for a signed request.

    The witness refuses a request signed more than `SIGNATURE_WINDOW_S` from its own clock. Only
    a difference that the bounds of both offsets show is a problem. A host that gave no time is
    not judged.
    """
    owner = {role: host.id for host in hosts for role in host.roles}
    witness = owner.get("witness", "")
    them = offsets.get(witness)
    found: dict[str, str] = {}
    if them is None:
        return found
    for role in ("router", "standby-router"):
        host = owner.get(role)
        ours = offsets.get(host or "")
        if host is None or host == witness or ours is None or host in found:
            continue
        ahead, behind = ours[0] - them[1], them[0] - ours[1]
        if max(ahead, behind) <= SIGNATURE_WINDOW_S:
            continue
        way = "ahead of" if ahead > behind else "behind"
        found[host] = (
            f"this host's clock runs at least {max(ahead, behind):.1f}s {way} the clock of "
            f"{witness}, where the witness runs, which refuses a request signed more than "
            f"{SIGNATURE_WINDOW_S:g}s from its own clock; synchronise the hosts' clocks, as "
            "with NTP"
        )
    return found


def local_ports(span: str, reserved: str) -> frozenset[int]:
    """Return the ports of `ip_local_port_range` less those of `ip_local_reserved_ports`.

    The result is empty for a range that is not two port numbers.
    """
    bounds = span.split()
    if len(bounds) != 2 or not all(bound.isdecimal() for bound in bounds):
        return frozenset()
    kept = set(range(int(bounds[0]), int(bounds[1]) + 1))
    for part in reserved.strip().split(","):
        low, _, high = part.strip().partition("-")
        if low.isdecimal() and (high or low).isdecimal():
            kept -= set(range(int(low), int(high or low) + 1))
    return frozenset(kept)


def _span(ports: Sequence[int]) -> str:
    """Return sorted ports as runs, such as `20000-20049, 20060`."""
    runs: list[list[int]] = []
    for port in sorted(ports):
        if runs and port == runs[-1][-1] + 1:
            runs[-1].append(port)
        else:
            runs.append([port])
    return ", ".join(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]) for run in runs)


def ucx_problems(
    env: Mapping[str, str],
    host: Host,
    ports: Sequence[Port],
    local: frozenset[int],
    tcp: Sequence[str],
) -> list[str]:
    """Return what keeps the UCX TCP listeners of the engines `tcp` names on `host` from a port.

    Each listener takes a port of its engine's range at the engine's address. A port that
    another of the fleet's processes on the host listens on, another engine's range, or a port
    that outgoing connections take as their source port can hold it. `local` holds those.
    """
    problems: list[str] = []
    spans: list[tuple[str, str, range]] = []
    for role in host.roles:
        if role not in tcp:
            continue
        n = int(role.split("-")[1])
        name = f"NARWHAL_NODE_{n}_UCX_TCP_PORT_RANGE"
        text = value(env, n, "UCX_TCP_PORT_RANGE", default_ports(n)["UCX_TCP_PORT_RANGE"])
        low, _, high = text.partition("-")
        if not (low.isdecimal() and high.isdecimal()):
            # `deploy.inputs` refuses a range that is not LOW-HIGH.
            continue
        span = range(int(low), int(high) + 1)
        address = value(env, n, "IP") or "*"
        problems.extend(
            f"port {port.number}, where {port.what} will listen, lies in {role}'s UCX TCP port "
            f"range {text}, where its UCX listeners take ports; set {name} to a range without "
            f"it, or give {port.what} {port.move}"
            for port in ports
            if port.number in span and _overlaps(port.address, address)
        )
        for other, other_text, other_span in spans:
            if span.start < other_span.stop and other_span.start < span.stop:
                problems.append(
                    f"{role}'s UCX TCP port range {text} overlaps {other}'s, {other_text}; set "
                    f"{name} to a range of its own on this host"
                )
        spans.append((role, text, span))
        shared = sorted(local.intersection(span))
        if shared:
            problems.append(
                f"{role}'s UCX TCP port range {text} shares {_span(shared)} with the host's "
                "net.ipv4.ip_local_port_range, from which outgoing connections take their "
                f"source ports and hold them in TIME-WAIT; set {name} to a range outside it, or "
                "reserve the range with net.ipv4.ip_local_reserved_ports"
            )
    return problems


def inspect_host(
    ssh: SSH,
    host: Host,
    ports: Sequence[Port],
    own: Mapping[str, set[str]],
    asks: Asked | None = None,
    clock: Callable[[], float] = time.time,
) -> Checked:
    """Return what keeps `host` from running the fleet.

    That is its Docker daemon's problems, each port two of the fleet's own processes would share,
    each port the fleet listens on that another process holds, each address a process binds that
    the host does not hold, and each checkpoint directory and engine image of `asks` that it
    lacks. `own` holds the run's recorded containers on the host, by process name. A port that
    one of them holds, or one that `started` finds, is free for the run.
    """
    asks = asks or Asked()
    sent_at = clock()
    files = remote.files(ssh.run(host, "access", OPERATION, script(asks)))
    received_at = clock()

    def text(name: str) -> str:
        return files.get(name, b"").decode(errors="replace")

    status = int(text("info.status").strip() or 1)
    info = subprocess.CompletedProcess(["docker", "info"], status, text("info"), text("info.err"))

    def answered(
        argv: Sequence[str], *, input: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return info

    problems = supervision.check_docker_host(answered)
    docker = not problems
    listeners = parse_ss(text("listeners")) if "listeners" in files else parse_proc(text("proc"))
    containers = [json.loads(line) for line in text("containers").splitlines() if line.strip()]
    owners = parse_cgroups(text("cgroups"))
    inspected = json.loads(text("inspect") or "[]")
    tokens = {role: set(_OWNER.findall(text(f"launch.{role}"))) for role in asks.launches}
    unrecorded = started(containers, asks.run, tokens, asks.stack)
    own = {name: own.get(name, set()) | unrecorded.get(name, set()) for name in {*own, *unrecorded}}
    problems += clashes(ports)
    if asks.project:
        problems += shared_project(containers, asks.project, asks.run)
    for port in ports:
        held = [
            listener
            for listener in listeners
            if listener.port == port.number and _overlaps(port.address, listener.address)
        ]
        if not held:
            continue
        if _ours(port, held, own.get(port.process, set()), containers, owners):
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
    addresses = parse_addresses(text("addresses"))
    # A name the host was not asked, or has no `getent` to answer, is left unjudged.
    names = {
        name: _resolved(text(f"name.{index}"))
        for index, name in enumerate(asks.names)
        if text(f"name.{index}.status").strip() in {"0", "2"}
    }
    for port in ports:
        if problem := _unheld(port, addresses, names):
            problems.append(problem)
    for index, (path, roles) in enumerate(asks.directories):
        state = text(f"directory.{index}").strip()
        if state in {"absent", "empty"}:
            lacks = "does not exist" if state == "absent" else "holds no file"
            serve = "serves" if len(roles) == 1 else "serve"
            problems.append(
                f"the model directory {path}, which {_roles(roles)} {serve}, {lacks} on this "
                f"host, and the fleet names no model source to stage it from; stage the "
                f"checkpoint there, or set {SOURCE_ENV}"
            )
    for index, (image, roles) in enumerate(asks.images):
        if text(f"image.{index}").strip() not in {"", "0"}:
            run = "runs" if len(roles) == 1 else "run"
            problems.append(
                f"the engine image {image}, which {_roles(roles)} {run}, is not on this host, "
                "and the release does not pull it; pull or load it there, or set "
                "NARWHAL_ENGINE_IMAGE to an image the host holds"
            )
    return Checked(
        problems,
        docker,
        local_ports(text("ephemeral"), text("reserved")),
        clock_offset(text("clock"), sent_at, received_at),
    )


def recorded_in(directory: Path) -> dict[str, dict[str, set[str]]]:
    """Return `recorded` of the run directory's record, or nothing before its first run."""
    if not (directory / run_record.RECORD).is_file():
        return {}
    return recorded(run_record.read(directory))


def run_in(directory: Path) -> tuple[str, bool]:
    """Return the run ID of the run directory's record, and whether it reached `monitoring`.

    Before the run's first run, the ID is empty.
    """
    if not (directory / run_record.RECORD).is_file():
        return "", False
    record = run_record.read(directory)
    stages = record["stages"].values()
    return str(record["run_id"]), any(entry["stage"] == "monitoring" for entry in stages)
