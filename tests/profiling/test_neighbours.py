"""Tests for the neighbour load on colocated engines."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from narwhal.backends import load as load_backend
from narwhal.profiling.probe.neighbours import ColocatedWorkload, NeighbourLoad
from narwhal.types import Role

PEERS = [("e1", "http://e1:8000", Role.PREFILL), ("e2", "http://e2:8000", Role.DECODE)]
# 500 requests/s per neighbour, 5 input tokens and 2 decode output tokens.
WORKLOAD = ColocatedWorkload(500.0, 500.0, 5, 5, 2)


class Served:
    """Request handler that counts the completions served by the fake engines."""

    def __init__(self, engines) -> None:
        self.engines = engines
        self.count = 0
        self.target = 0
        self.reached = asyncio.Event()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer a request and count it when it is a completion."""
        response = await self.engines.handle(request)
        if request.url.path == "/v1/completions":
            self.count += 1
            if self.count >= self.target:
                self.reached.set()
        return response

    async def wait(self, more: int) -> None:
        """Wait until a number of further completions are served."""
        self.target, self.reached = self.count + more, asyncio.Event()
        await self.reached.wait()


@pytest.fixture
async def served(engines):
    """Counting handler over the fake engines."""
    return Served(engines)


@pytest.fixture
async def load(served):
    """Neighbour load on one prefill peer and one decode peer."""
    async with httpx.AsyncClient(transport=httpx.MockTransport(served.handle)) as client:
        yield NeighbourLoad(client, PEERS, "m", load_backend("vllm").dialect, 3.8, WORKLOAD, 1.0)


@pytest.mark.anyio
async def test_neighbour_load_reports_the_traffic_each_peer_served(load, served):
    await load.start()
    await served.wait(4)

    evidence = await load.stop()

    assert evidence["completed_prefill"] >= 1
    assert evidence["completed_decode"] >= 1
    assert evidence["peers"]["e1"]["role"] == "prefill"
    assert evidence["peers"]["e2"]["error"] is None
    assert evidence["prefill_rps"] > 0


@pytest.mark.anyio
async def test_a_resumed_load_serves_the_new_roles_and_reports_the_pause(load, served):
    await load.start()
    await load.pause()
    await load.resume({"e1": Role.DECODE})
    await served.wait(4)

    evidence = await load.stop(drain=True)

    assert evidence["paused_s"] >= 0
    assert evidence["peers"]["e1"]["completed_by_role"]["decode"] >= 1


@pytest.mark.anyio
async def test_a_neighbour_that_fails_during_warm_up_stops_the_load(load, engines):
    engines["e2"].statuses["/v1/completions"] = 500
    with pytest.raises(RuntimeError, match="failed during warmup: e2: "):
        await load.start()


@pytest.mark.anyio
async def test_a_neighbour_that_fails_during_measurement_fails_the_stop(load, engines, served):
    await load.start()
    engines["e2"].statuses["/v1/completions"] = 500
    await served.wait(3)

    with pytest.raises(RuntimeError, match="neighbour load failed: e2: "):
        await load.stop()


@pytest.mark.anyio
async def test_a_neighbour_prompt_beyond_the_context_stops_the_load(load, engines):
    engines["e2"].max_model_len = 6
    with pytest.raises(ValueError, match="neighbour e2: 5\\+2 exceeds max_model_len 6"):
        await load.start()
