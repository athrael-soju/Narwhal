"""Fixtures for the fleet tests: a fake router pair and the `narwhal fleet` command over it."""

from __future__ import annotations

import functools
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from narwhal import command
from narwhal.fleet import actions, cli, routers
from narwhal.fleet.routers import RouterClient

HOLDER = "http://r0:8000"
STANDBY = "http://r1:8000"
TOKEN = "a" * 64
REFUSAL = {
    "error": {
        "message": "this router does not control the fleet",
        "type": "standby",
        "code": "standby",
        "reason": "shadowing",
    }
}


class Fleet:
    """Fake router pair with fleet state, lifecycle and membership behind a mock transport."""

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
        """Set the lifecycle record of an engine and add the engine to the membership."""
        self.lifecycle["engines"][iid] = record
        if all(entry["iid"] != iid for entry in self.membership["engines"]):
            self.membership["engines"].append({"iid": iid, "role": "decode"})

    def wave(self, *members: str, state: str = "drained") -> None:
        """Hold a whole-wave restart whose members are in one lifecycle state."""
        self.lifecycle["wave"] = {"id": "w1", "active": True}
        for iid in members:
            self.set(iid, state=state, wave_id="w1")

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer a router request as the holder or as the standby."""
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
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"error": {"code": "router_token_required"}})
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
        """Router client over the fake routers."""
        return RouterClient(
            urls or self.urls,
            timeout_s=1.0,
            transport=httpx.MockTransport(self.handle),
            headers={"Authorization": f"Bearer {TOKEN}"},
            retry_s=0,
        )


@pytest.fixture
def fleet() -> Fleet:
    """Fake router pair with one prefill engine and one decode engine."""
    return Fleet()


class SlowFleet(Fleet):
    """Fake router pair whose standby never answers and whose holder answers after a second."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0

    def clock(self) -> float:
        """Time in seconds that the requests took."""
        return self.now

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer as the holder after one second, or pass the read timeout of the request."""
        timeout = request.extensions["timeout"]["read"]
        hangs = request.url.host == httpx.URL(STANDBY).host
        self.now += timeout if hangs else min(timeout, 1.0)
        if hangs or timeout < 1.0:
            raise httpx.ReadTimeout("no answer", request=request)
        return super().handle(request)


@pytest.fixture
def slow_fleet(monkeypatch: pytest.MonkeyPatch) -> SlowFleet:
    """Fake router pair with a standby that never answers, on a fake clock."""
    fleet = SlowFleet()
    clock = SimpleNamespace(monotonic=fleet.clock)
    monkeypatch.setattr(actions, "time", clock)
    monkeypatch.setattr(routers, "time", clock)
    return fleet


@pytest.fixture
def client(fleet: Fleet) -> RouterClient:
    """Router client over both fake routers."""
    return fleet.client()


@pytest.fixture
def configured() -> list[dict[str, Any]]:
    """Engine entries of a fleet file that matches the fake fleet."""
    return [
        {"iid": "p0", "url": "http://p0:8000", "role": "prefill"},
        {"iid": "d0", "url": "http://d0:8000", "role": "decode"},
    ]


@pytest.fixture
def narwhal_fleet(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[..., int]:
    """Run `narwhal fleet` against the fake router pair."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN", raising=False)
    transport = httpx.MockTransport(fleet.handle)
    monkeypatch.setattr(
        cli, "RouterClient", functools.partial(RouterClient, transport=transport, retry_s=0)
    )

    def run(*argv: str) -> int:
        return command.main(["fleet", *argv, "--router", HOLDER, "--router", STANDBY])

    return run
