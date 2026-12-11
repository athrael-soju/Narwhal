"""Tests for prefill seat limits and decode placement on engines whose seats are all taken."""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from narwhal.profiling.store import ProfileStore
from narwhal.serving.seats import prefill_seats
from narwhal.types import Role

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
    ("queue_c", "seats"),
    [
        pytest.param(None, 18, id="no-queue-constant"),
        pytest.param(0.0, 19, id="shared-constant"),
        pytest.param(0.01, 18, id="constant-for-each-prompt"),
    ],
)
def test_prefill_seats_follow_the_queue_price(build, make_config, queue_c, seats):
    cfg = make_config()
    ProfileStore(cfg.profiles_path).put(dataclasses.replace(profile("p0"), ttft_queue_c=queue_c))
    router = build(cfg).state.router
    # A 1,000-token prompt takes 0.11 s alone, 0.01 s of it the curve constant.
    router.input_lengths.add(1000)

    assert prefill_seats(router, "p0") == seats
