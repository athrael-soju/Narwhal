"""Fake routers of a pair for `narwhal fleet`.

They share the fleet's membership and lifecycle state, as the routers of a pair share it through
their handoff. They answer fleet-state reads and actions only while they hold the lease.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import socketserver
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from narwhal.deployment.hosts import Host, RemoteError

TOKEN = "0123456789abcdef" * 4
ROUTER_A = "http://router-a.invalid:8000"
ROUTER_B = "http://router-b.invalid:8000"


def entry(iid: str, role: str = "decode") -> dict[str, Any]:
    return {
        "iid": iid,
        "url": f"http://{iid}.invalid:8001",
        "role": role,
        "attestation_url": f"http://{iid}.invalid:8010/v1/attestation",
    }


class Fleet:
    """The state the routers of a pair share through their handoff.

    It holds membership, each engine's lifecycle state and the breaker's ejections.
    """

    def __init__(self, engines: list[dict[str, Any]]) -> None:
        self.members = {e["iid"]: dict(e) for e in engines}
        self.states = dict.fromkeys(self.members, "active")
        self.errors: dict[str, str] = {}
        self.ejected: set[str] = set()
        # Engines the breaker holds out of placement before its probe ejects them.
        self.quarantined: set[str] = set()
        # Blocked engines the router reports need a new process.
        self.relaunch: set[str] = set()
        self.generation = 1
        # Lifecycle reads that leave a draining engine draining, and the state it ends in.
        self.drain_reads = 0
        self.drain_to = "drained"
        # Requests the router refuses, by (path, engine): (status, error).
        self.refusals: dict[tuple[str, str], tuple[int, str]] = {}


class Router:
    """One fake router of the pair.

    It answers fleet-state reads and actions only while it holds the lease, and refuses an action
    without the control token.
    """

    def __init__(self, url: str, fleet: Fleet, *, controls: bool, token: str = TOKEN) -> None:
        self.url = url
        self.fleet = fleet
        self.controls = controls
        self.token = token

    def _refused(self) -> httpx.Response:
        error = {"message": "this router does not control the fleet", "reason": "shadowing"}
        return httpx.Response(503, json={"error": {**error, "type": "standby", "code": "standby"}})

    def lifecycle(self, error: str = "") -> dict[str, Any]:
        fleet = self.fleet
        engines = {}
        for iid, state in fleet.states.items():
            if state == "draining" and fleet.drain_reads <= 0:
                state = fleet.states[iid] = fleet.drain_to
            engines[iid] = {
                "state": state,
                "accepts_new": state == "active"
                and iid not in fleet.ejected
                and iid not in fleet.quarantined,
                "error": fleet.errors.get(iid, ""),
                "checks": [],
                "relaunch": iid in fleet.relaunch,
            }
        return {
            "router": {"controls_fleet": self.controls, "ready": self.controls},
            "engines": engines,
            "error": error,
        }

    def state(self) -> dict[str, Any]:
        fleet = self.fleet
        pools: dict[str, list[str]] = {"prefill": [], "decode": []}
        for iid, member in fleet.members.items():
            pools[member["role"]].append(iid)
        return {
            "ha": {"epoch": 7, "holder": self.url, "ready": self.controls},
            "pools": pools,
            "ejected": sorted(fleet.ejected),
            "draining": sorted(i for i, s in fleet.states.items() if s != "active"),
            "quarantined": sorted(fleet.quarantined),
        }

    def membership(self, join: dict[str, Any] | None = None, error: str = "") -> dict[str, Any]:
        return {
            "schema": "narwhal.membership",
            "generation": self.fleet.generation,
            "engines": list(self.fleet.members.values()),
            "leaving": [],
            "error": error,
            "join": join,
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        fleet = self.fleet
        path = request.url.path
        if request.method == "GET" and path == "/ready":
            if self.controls:
                return httpx.Response(
                    200, json={"status": "ready", "control_ready": True, "reason": ""}
                )
            return httpx.Response(
                503, json={"status": "not_ready", "control_ready": False, "reason": "shadowing"}
            )
        if request.method == "GET":
            if not self.controls:
                return self._refused()
            if path == "/narwhal/lifecycle":
                fleet.drain_reads -= 1
                return httpx.Response(200, json=self.lifecycle())
            if path == "/narwhal/state":
                return httpx.Response(200, json=self.state())
            if path == "/narwhal/engines":
                return httpx.Response(200, json=self.membership())
            return httpx.Response(404)
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"error": {"code": "router_token_required"}})
        body = json.loads(request.content)
        if path == "/narwhal/engines":
            iid = body["iid"]
            if not self.controls:
                return httpx.Response(503, json=self.membership(error="not the lease holder"))
            if (path, iid) in fleet.refusals:
                code, error = fleet.refusals[(path, iid)]
                join = {"iid": iid, "joined": False, "checks": ["health"], "failures": [error]}
                return httpx.Response(code, json=self.membership(join, error))
            fleet.members[iid] = body
            fleet.states[iid] = "active"
            fleet.generation += 1
            join = {"iid": iid, "joined": True, "checks": ["health"], "failures": []}
            return httpx.Response(200, json=self.membership(join))
        [iid] = body["engines"]
        if not self.controls:
            return httpx.Response(503, json=self.lifecycle("router.controls_fleet is false"))
        if (path, iid) in fleet.refusals:
            code, error = fleet.refusals[(path, iid)]
            return httpx.Response(code, json=self.lifecycle(error))
        if iid not in fleet.members:
            return httpx.Response(409, json=self.lifecycle(f"unknown engine {iid}"))
        if path == "/narwhal/lifecycle/drain":
            fleet.states[iid] = "draining"
            return httpx.Response(200, json=self.lifecycle())
        if path == "/narwhal/lifecycle/readmit":
            if fleet.states[iid] not in ("drained", "blocked"):
                return httpx.Response(409, json=self.lifecycle(f"{iid} is {fleet.states[iid]}"))
            fleet.states[iid] = "active"
            fleet.ejected.discard(iid)
            return httpx.Response(200, json=self.lifecycle())
        return httpx.Response(404)


class Pair:
    """Both routers at their own addresses.

    `takeover` hands the lease from the router that holds it to the other once the request it
    selects has been answered.
    """

    def __init__(
        self,
        fleet: Fleet,
        *,
        urls: Sequence[str] = (ROUTER_A, ROUTER_B),
        holder: str = ROUTER_B,
        token: str = TOKEN,
    ) -> None:
        self.routers = {
            url: Router(url, fleet, controls=url == holder, token=token) for url in urls
        }
        self.calls: list[tuple[str, str, str]] = []
        self.takeover: Callable[[httpx.Request, int], bool] | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        base = f"{request.url.scheme}://{request.url.host}:{request.url.port}"
        router = self.routers[base]
        self.calls.append((base, request.method, request.url.path))
        response = router.handle(request)
        if self.takeover is not None and self.takeover(request, len(self.calls)):
            self.takeover = None
            for each in self.routers.values():
                each.controls = not each.controls
        return response

    def posts(self) -> list[tuple[str, str]]:
        return [(base, path) for base, method, path in self.calls if method == "POST"]


class _Handler(http.server.BaseHTTPRequestHandler):
    """The handler of one HTTP request on a Unix socket, answered with a fake router's response.

    The request's Host header names the router, as a forward to its host would reach it.
    """

    protocol_version = "HTTP/1.1"

    def _answer(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        request = httpx.Request(
            self.command,
            f"http://{self.headers['host']}{self.path}",
            headers=dict(self.headers),
            content=self.rfile.read(length) if length else b"",
        )
        response = self.server.handle(request)  # type: ignore[attr-defined]
        content = response.content
        self.send_response(response.status_code)
        for name, value in response.headers.items():
            if name.lower() not in ("content-length", "transfer-encoding"):
                self.send_header(name, value)
        self.send_header("content-length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    do_GET = do_POST = do_PUT = do_DELETE = _answer

    def log_message(self, format: str, *args: Any) -> None:
        return None


@dataclass
class Forwarded:
    """What a fake `SSH.forward` holds: its sockets, and a `check` that fails once `ended`."""

    sockets: Mapping[str, Path]
    host: str
    log: Path
    ended: str = ""

    def check(self) -> None:
        if self.ended:
            raise RemoteError(self.host, "fleet", "forward", self.log, f": {self.ended}")


@dataclass
class ForwardingSSH:
    """A stand-in for `SSH`.

    Each forward is a Unix socket that serves the fake routers of `handle`. A request reaches a
    router only through the forward to its host.

    `refuse` lists the hosts whose forward fails as `ssh` does when it cannot connect, and `ended`
    the hosts whose forward's `ssh` has exited by the time it is checked.
    """

    handle: Callable[[httpx.Request], httpx.Response]
    directory: Path
    refuse: Sequence[str] = ()
    ended: Sequence[str] = ()
    forwards: list[tuple[str, str, dict[str, tuple[str, int]]]] = field(default_factory=list)
    logs: list[Path] = field(default_factory=list)

    def __call__(self, env: Mapping[str, str], logs: Path) -> ForwardingSSH:
        self.logs.append(logs)
        return self

    @contextlib.contextmanager
    def forward(
        self, host: Host, stage: str, forwards: Mapping[str, tuple[str, int]]
    ) -> Iterator[Forwarded]:
        self.forwards.append((host.id, stage, dict(forwards)))
        log = self.directory / f"{host.id}.log"
        if host.id in self.refuse:
            log.write_text(
                "\n[forwards of fleet]\nrouter.sock:192.0.2.10:8000\n"
                "ssh: connect to host 192.0.2.10 port 22: Connection refused\nexit=255\n"
            )
            raise RemoteError(host.id, stage, "forward router.sock", log, ": ssh exited 255")
        if host.id in self.ended:
            # Its sockets accept nothing: the forward's ssh has ended.
            log.write_text(
                "\n[forwards of fleet]\nrouter.sock:192.0.2.10:8000\n"
                "Connection to 192.0.2.10 closed by remote host.\n"
            )
            sockets = {name: self.directory / f"{host.id}-{name}.gone" for name in forwards}
            yield Forwarded(sockets, host.id, log, "ssh exited 255")
            return
        with contextlib.ExitStack() as stack:
            sockets = {}
            for name in forwards:
                path = self.directory / f"{host.id}-{name}.sock"
                server = socketserver.ThreadingUnixStreamServer(str(path), _Handler)
                server.daemon_threads = True
                server.handle = self.handle  # type: ignore[attr-defined]
                threading.Thread(target=server.serve_forever, daemon=True).start()
                stack.callback(server.server_close)
                stack.callback(server.shutdown)
                sockets[name] = path
            yield Forwarded(sockets, host.id, log)
