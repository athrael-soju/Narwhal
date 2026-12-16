"""Tests for prefill seat limits and decode placement on engines whose seats are all taken."""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from narwhal.profiling.store import ProfileStore
from narwhal.serving.seats import prefill_seats
from narwhal.types import Role

from ..conftest import CONTRACT
from .conftest import MODEL, profile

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


async def test_full_decode_engine_of_build_waits_for_its_seat(
    build, make_config, connect, engines, journal
):
    four = (("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    app = build(make_config(four, pin=True))
    router = app.state.router
    router.builds.accept(CONTRACT, ["p1", "d1"])
    for iid in ("p1", "d1"):
        router.builds.record(iid, CONTRACT)
    router.sync_builds()
    router.scheduler.eject("p1", "liveness")
    router.sequence_limits["d0"] = 1
    client = await connect(app)
    finish = asyncio.Event()
    engines.queue("d0", finish)
    body = {"model": MODEL, "prompt": "hi", "max_tokens": 4}

    first = asyncio.create_task(client.post("/v1/completions", json=body))
    await engines.arrived(2)
    second = asyncio.create_task(client.post("/v1/completions", json=body))
    await asyncio.wait_for(engines.arrived(4), 2)
    finish.set()
    replies = await asyncio.gather(first, second)

    assert [reply.status_code for reply in replies] == [200, 200]
    assert [row["decode_iid"] for row in journal()] == ["d0", "d0"]
