"""Tests for prefill seat limits, and decode admission and placement on full decode engines."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import anyio
import httpx
import pytest

from narwhal.profiling.store import ProfileStore
from narwhal.serving.policy import ServingPolicy
from narwhal.serving.seats import prefill_seats
from narwhal.types import Request, Role

from .conftest import MODEL, Engines, profile

pytestmark = pytest.mark.anyio

FLEET = (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))


@pytest.mark.parametrize("length", [{"max_tokens": 16}, {}], ids=["length-known", "length-unknown"])
async def test_full_engines_without_an_attested_limit_share_the_overflow(
    build, make_config, connect, engines, length
):
    app = build(make_config(FLEET, pin=True))
    client = await connect(app)
    finish = asyncio.Event()
    for iid in ("d0", "d1"):
        engines.queue(iid, *[finish] * 48)
    body = {"model": MODEL, "prompt": "hi", "stream": True, **length}

    sent = [asyncio.create_task(client.post("/v1/completions", json=body)) for _ in range(48)]
    await engines.arrived(96)
    placed = sorted(len(engines.legs(iid)) for iid in ("d0", "d1"))
    finish.set()
    replies = await asyncio.gather(*sent)

    assert not app.state.router.sequence_limits
    assert placed[0] >= 20, placed
    assert {reply.status_code for reply in replies} == {200}


@pytest.mark.parametrize(
    ("queue", "seats"),
    [
        pytest.param({}, 18, id="no-queue-time"),
        pytest.param({"ttft_queue_b": 0.0, "ttft_queue_c": 0.0}, 18, id="never-more-seats"),
        pytest.param({"ttft_queue_b": 0.0, "ttft_queue_c": 0.05}, 13, id="time-for-each-prompt"),
        pytest.param({"ttft_queue_b": 0.0001, "ttft_queue_c": 0.0}, 10, id="time-for-each-token"),
    ],
)
def test_prefill_seats_follow_queue_price(build, make_config, queue, seats):
    cfg = make_config()
    ProfileStore(cfg.profiles_path).put(dataclasses.replace(profile("p0"), **queue))
    router = build(cfg).state.router
    # A 1,000-token prompt takes 0.11 s alone, 0.01 s of it the curve constant.
    router.input_lengths.add(1000)

    assert prefill_seats(router, "p0") == seats


async def fill_fresh_engine(router: Any, engines: Engines, resident: Request) -> None:
    """Fill the one seat of d0, the only decode engine with a fresh handoff path from p0."""
    router.lifecycle_transport = httpx.MockTransport(engines.http)
    engines.queue("d0/pd_role_switch", *[(200, {"success": True})] * 2)
    assert await router.refresh_transfer_state("d0") is None
    router.role_switch.forget("http://d1:8000")
    engines.requests.clear()
    router.sequence_limits["d0"] = 1
    router.monitor.instances["d0"].decode[resident.rid] = resident


@pytest.mark.parametrize("queued", [False, True], ids=["unqueued", "queued"])
async def test_a_decode_leg_takes_a_full_fresh_engine_over_a_stale_one(
    build, make_config, connect, engines, queued
):
    serving = ServingPolicy(queue_capacity=4, queue_timeout_s=60.0) if queued else ServingPolicy()
    app = build(make_config(FLEET, backend="sglang", connector="mooncake", serving=serving))
    client, router = await connect(app), app.state.router
    await fill_fresh_engine(router, engines, Request("r0", 8))
    resident = router.monitor.instances["d0"].decode

    request = asyncio.create_task(client.post("/v1/completions", json={"prompt": "hi"}))
    if queued:
        await anyio.wait_all_tasks_blocked()
        assert not request.done()
        resident.clear()
        router.dispatcher.notify()

    assert (await request).status_code == 200
    assert [host for host, path, _ in engines.requests if host != "p0"] == ["d0"]


@pytest.mark.parametrize(
    ("wanted_len", "status", "reason"),
    [
        pytest.param(50, 200, None, id="seat-frees-in-time"),
        pytest.param(0, 429, "slot_wait", id="seat-never-frees"),
    ],
)
async def test_decode_admission_counts_only_engines_with_a_fresh_path(
    build, make_config, connect, engines, journal, wanted_len, status, reason
):
    cfg = make_config(FLEET, backend="sglang", connector="mooncake", admission="predictive")
    app = build(cfg)
    client, router = await connect(app), app.state.router
    await fill_fresh_engine(router, engines, Request("r0", 8, wanted_len=wanted_len))

    response = await client.post("/v1/completions", json={"prompt": "hi"})

    [row] = journal()
    assert (response.status_code, row["reason"]) == (status, reason)
    assert row["admission_price"]["slot_wait_s"] > 0
