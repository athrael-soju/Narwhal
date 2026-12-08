"""Tests for the role switch of SGLang engines."""

from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace

import httpx
import pytest

from narwhal.backends.sglang import role_switch
from narwhal.backends.sglang.role_switch import SglangRoleSwitch
from narwhal.backends.sglang.runtime import PENDING_RELEASES
from narwhal.types import Role

BASE = "http://e0:8000"
GRAPHS = "decode_cuda_graph_memory_gb"


def info(mode, **state):
    """Server information of an engine in a role."""
    return {"internal_states": [{"disaggregation_mode": mode, **state}]}


@pytest.mark.parametrize(
    ("payload", "role"),
    [(info("prefill"), Role.PREFILL), (info("decode"), Role.DECODE), (info("null"), None),
     ({"internal_states": []}, None), ({"internal_states": ["x"]}, None)],
)  # fmt: skip
@pytest.mark.anyio
async def test_role_reads_the_schedulers_live_role(engine_client, payload, role):
    async with engine_client({"/server_info": payload}) as client:
        assert await SglangRoleSwitch().role(client, BASE) is role


@pytest.mark.anyio
async def test_switch_to_the_current_role_sends_no_switch(engine_client):
    seen = []
    async with engine_client({"/server_info": info("prefill")}, seen) as client:
        await SglangRoleSwitch().switch(client, BASE, Role.PREFILL)

    assert [request.url.path for request in seen] == ["/server_info"]


@pytest.mark.parametrize(
    ("state", "launch", "budget"),
    [
        pytest.param({GRAPHS: 3}, {GRAPHS: 2}, {GRAPHS: 3.0}, id="engine-budget"),
        pytest.param({GRAPHS: 0}, {GRAPHS: 2}, {GRAPHS: 2.0}, id="launch-budget"),
        pytest.param({}, None, {}, id="no-budget"),
    ],
)
@pytest.mark.anyio
async def test_switch_to_decode_sends_the_cuda_graph_memory_budget(
    engine_client, state, launch, budget
):
    seen = []
    routes = {"/server_info": info("prefill", **state), "/pd_role_switch": {"success": True}}
    async with engine_client(routes, seen) as client:
        await SglangRoleSwitch().switch(client, BASE, Role.DECODE, launch)

    assert json.loads(seen[-1].content) == {"new_role": "decode", **budget}


@pytest.mark.anyio
async def test_switch_to_prefill_sends_only_the_role(engine_client):
    seen = []
    routes = {
        "/server_info": info("decode", decode_cuda_graph_memory_gb=3),
        "/pd_role_switch": {"success": True},
    }
    async with engine_client(routes, seen) as client:
        await SglangRoleSwitch().switch(client, BASE, Role.PREFILL)

    assert json.loads(seen[-1].content) == {"new_role": "prefill"}


@pytest.mark.parametrize(("read", "allowed"), [(5.0, 60.0), (90.0, 90.0), (None, None)])
@pytest.mark.anyio
async def test_switch_allows_the_engine_at_least_a_minute_to_reply(engine_client, read, allowed):
    seen = []
    routes = {"/server_info": info("prefill"), "/pd_role_switch": {"success": True}}
    timeout = httpx.Timeout(5.0, read=read)
    async with engine_client(routes, seen, timeout=timeout) as client:
        await SglangRoleSwitch().switch(client, BASE, Role.DECODE)

    assert seen[-1].extensions["timeout"]["read"] == allowed


@pytest.mark.parametrize(
    "reply",
    [{"success": False, "message": "busy"}, ["busy"]],
    ids=["refused", "not-an-object"],
)
@pytest.mark.anyio
async def test_switch_fails_when_the_engine_refuses_it(engine_client, reply):
    routes = {"/server_info": info("prefill"), "/pd_role_switch": reply}
    async with engine_client(routes) as client:
        with pytest.raises(ValueError, match=r"switch to decode: .*busy"):
            await SglangRoleSwitch().switch(client, BASE, Role.DECODE)


BUSY = "instance is not idle; drain all requests"


@pytest.mark.parametrize(
    ("refusals", "wait_releases", "switched"),
    [
        pytest.param([(30.0, PENDING_RELEASES)], True, True, id="releases-end"),
        pytest.param([(60.0, PENDING_RELEASES)], True, False, id="releases-stay"),
        pytest.param([(30.0, PENDING_RELEASES)], False, False, id="releases-in-recovery"),
        pytest.param([(20.0, PENDING_RELEASES), (25.0, BUSY)], True, True, id="releases-then-busy"),
        pytest.param([(30.0, BUSY)], True, False, id="busy"),
    ],
)
@pytest.mark.anyio
async def test_a_controller_switch_outlasts_the_kv_releases_that_an_engine_holds(
    monkeypatch, refusals, wait_releases, switched
):
    now = 0.0

    async def sleep(seconds):
        nonlocal now
        now += seconds

    def answer(request):
        if request.url.path == "/server_info":
            return httpx.Response(200, json=info("decode"))
        for until, refusal in refusals:
            if now < until:
                return httpx.Response(400, json={"success": False, "message": refusal})
        return httpx.Response(200, json={"success": True})

    monkeypatch.setattr(role_switch, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(role_switch, "asyncio", SimpleNamespace(sleep=sleep))
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        change = SglangRoleSwitch().switch(client, BASE, Role.PREFILL, wait_releases=wait_releases)
        with contextlib.nullcontext() if switched else pytest.raises(httpx.HTTPStatusError):
            await change
