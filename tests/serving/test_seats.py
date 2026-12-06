"""Tests for decode placement on engines whose seats are all taken."""

from __future__ import annotations

import asyncio

import pytest

from narwhal.types import Role

from .conftest import MODEL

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
