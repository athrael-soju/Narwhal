"""Tests for transfer state refreshes of SGLang decode engines that hold KV memory."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from narwhal.backends.sglang import role_switch
from narwhal.backends.sglang.runtime import PENDING_RELEASES
from narwhal.config import EngineSpec
from narwhal.runtime.transfer_refresh import refresh_consumers
from narwhal.types import Request, Role

pytestmark = pytest.mark.anyio

ENGINES = (("p0", Role.PREFILL), ("d0", Role.DECODE))


class Releasing:
    """SGLang engines that refuse role switches while they hold KV memory of aborted transfers."""

    def __init__(self, refusals: int) -> None:
        self.router = None
        self.refusals = refusals
        self.switches: list[tuple[str, str]] = []
        self.placed_while_refused: list[bool] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Engine response to a role switch or a server information request."""
        host = request.url.host
        if request.url.path != "/pd_role_switch":
            return httpx.Response(200, json={"internal_states": [{}]})
        if self.refusals:
            self.refusals -= 1
            live = {inst.iid for inst in self.router.scheduler.live_instances()}
            self.placed_while_refused.append(host in live)
            return httpx.Response(400, json={"success": False, "message": PENDING_RELEASES})
        self.switches.append((host, json.loads(request.content)["new_role"]))
        return httpx.Response(200, json={"success": True})


@pytest.fixture
def releasing(make_router, monkeypatch):
    """Factory for an SGLang router whose decode engine d0 has a stale path from p0."""
    monkeypatch.setattr(role_switch, "IDLE_WAIT_S", 0.001)
    monkeypatch.setattr(role_switch, "IDLE_POLL_S", 0.002)

    def make(refusals: int):
        engines = Releasing(refusals)
        specs = [EngineSpec(iid, f"http://{iid}:8000", role) for iid, role in ENGINES]
        router = make_router(
            httpx.MockTransport(engines), engines=specs, backend="sglang", connector="mooncake"
        )
        engines.router = router
        router.role_switch.forget("http://d0:8000")
        return router, engines

    return make


@pytest.mark.parametrize("busy", [False, True], ids=["idle", "held"])
async def test_a_refresh_outlasts_the_kv_releases_of_its_decode_engine(releasing, busy):
    router, engines = releasing(refusals=3)
    resident = router.monitor.instances["d0"].decode
    if busy:
        resident["r1"] = Request("r1", 8)
        refresh_consumers(router)
        assert router.transfer_refresh.held == "d0"
        resident.clear()

    refresh_consumers(router)
    await asyncio.gather(*router.transfer_refresh.tasks)

    assert engines.placed_while_refused == [False] * 3
    assert engines.switches == [("d0", "prefill"), ("d0", "decode")]
    assert not router.stale_handoff("p0", "d0")
    assert router.transfer_refresh.held is None
    assert "d0" in {inst.iid for inst in router.scheduler.live_instances()}
