"""Give a fake router pair, clients of the pair and a `narwhal fleet` command that reaches it."""

from __future__ import annotations

import functools
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from narwhal import command
from narwhal.fleet import cli
from narwhal.fleet.routers import RouterClient

HOLDER = "http://r0:8000"
STANDBY = "http://r1:8000"
TOKEN = "a" * 64
# The body that a router without the lease returns for a fleet read.
REFUSAL = {
    "error": {
        "message": "this router does not control the fleet",
        "type": "standby",
        "code": "standby",
        "reason": "shadowing",
    }
}


class Fleet:
    """Answer each request as the router pair of one fleet and record each action in `sent`."""

    def __init__(self) -> None:
        self.urls = [HOLDER, STANDBY]
        self.holder: str | None = HOLDER
        self.down: set[str] = set()
        self.ready: dict[str, tuple[int, dict[str, Any]]] = {}
        self.answers: dict[tuple[str, str], Any] = {}
        self.drains_to = "drained"
        self.sent: list[tuple[str, dict[str, Any], str | None]] = []
        self.state: dict[str, Any] = {
            "pools": {"prefill": ["p0"], "decode": ["d0"]},
            "ejected": [],
            "draining": [],
            "quarantined": [],
            "ha": {"epoch": 3, "holder": "r0"},
        }
        self.lifecycle: dict[str, Any] = {"wave": {"id": "", "active": False}, "engines": {}}
        self.membership: dict[str, Any] = {
            "generation": 1,
            "engines": [{"iid": "p0", "role": "prefill"}, {"iid": "d0", "role": "decode"}],
            "leaving": [],
        }

    def set(self, iid: str, **record: Any) -> None:
        """Give engine `iid` this lifecycle record and make `iid` a member."""
        self.lifecycle["engines"][iid] = record
        if all(entry["iid"] != iid for entry in self.membership["engines"]):
            self.membership["engines"].append({"iid": iid, "role": "decode"})

    def wave(self, *members: str, state: str = "drained") -> None:
        """Start a whole-wave restart of `members` with each member in `state`."""
        self.lifecycle["wave"] = {"id": "w1", "active": True}
        for iid in members:
            self.set(iid, state=state, wave_id="w1")

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer `request` as the router at its origin."""
        origin = f"{request.url.scheme}://{request.url.netloc.decode()}"
        path = request.url.path
        if origin in self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if path == "/ready":
            held = origin == self.holder
            default = (200, {"control_ready": True}) if held else (503, {"reason": "shadowing"})
            status, body = self.ready.get(origin, default)
            return httpx.Response(status, json=body)
        if origin != self.holder:
            return httpx.Response(503, json=REFUSAL)
        if request.method == "GET":
            if path == "/metrics":
                return httpx.Response(200, text="")
            reads = {
                "/narwhal/state": self.state,
                "/narwhal/lifecycle": self.lifecycle,
                "/narwhal/engines": self.membership,
            }
            return httpx.Response(200, json=reads[path])
        body = json.loads(request.content)
        self.sent.append((path, body, request.headers.get("authorization")))
        engines = body.get("engines") or [body.get("iid")]
        answer = self.answers.get((path, engines[0]))
        if isinstance(answer, Exception):
            raise answer
        if answer is not None:
            return httpx.Response(answer[0], json=answer[1])
        for iid in engines:
            if path == "/narwhal/lifecycle/drain":
                self.set(iid, state=self.drains_to)
            elif path == "/narwhal/lifecycle/readmit":
                self.set(iid, state="active")
            else:
                self.membership["engines"].append({"iid": iid, "role": body.get("role")})
        return httpx.Response(200, json={})

    def client(self, *urls: str) -> RouterClient:
        """Return a client of `urls` that reaches this fleet, with both routers as the default."""
        return RouterClient(
            urls or self.urls, timeout_s=1.0, transport=httpx.MockTransport(self.handle), retry_s=0
        )


@pytest.fixture
def fleet() -> Fleet:
    """Return a fleet of two active engines that match the fleet file."""
    return Fleet()


@pytest.fixture
def client(fleet: Fleet) -> RouterClient:
    """Return a client of both routers of `fleet`."""
    return fleet.client()


@pytest.fixture
def configured() -> list[dict[str, Any]]:
    """Return the engines of the fleet file of `fleet`."""
    return [
        {"iid": "p0", "url": "http://p0:8000", "role": "prefill"},
        {"iid": "d0", "url": "http://d0:8000", "role": "decode"},
    ]


@pytest.fixture
def narwhal_fleet(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[..., int]:
    """Return a function that runs `narwhal fleet` with both routers of `fleet` in `tmp_path`."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN", raising=False)
    transport = httpx.MockTransport(fleet.handle)
    monkeypatch.setattr(
        cli, "RouterClient", functools.partial(RouterClient, transport=transport, retry_s=0)
    )

    def run(*argv: str) -> int:
        return command.main(["fleet", *argv, "--router", HOLDER, "--router", STANDBY])

    return run
