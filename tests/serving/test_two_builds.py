"""Tests for serving requests while the router accepts two engine builds."""

from __future__ import annotations

import asyncio

import pytest

from narwhal.serving.policy import ServingPolicy
from narwhal.types import Phase, Request, Role

from ..conftest import CONTRACT

pytestmark = pytest.mark.anyio

PROMPT = {"prompt": "hi", "max_tokens": 4}


def two_builds(router, upgraded: list[str]) -> None:
    """Accept a next build for engines that run it, and give the scheduler the build of each."""
    router.builds.accept(CONTRACT, upgraded)
    for iid in upgraded:
        router.builds.record(iid, CONTRACT)
    router.sync_builds()


@pytest.mark.parametrize(
    "queue", [{}, {"queue_capacity": 4, "queue_timeout_s": 5.0}], ids=["no-queue", "queue"]
)
async def test_decode_leg_retries_on_build_with_decode_engine(
    build, connect, make_config, engines, journal, queue
):
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)]
    serving = ServingPolicy(retry_base_s=0.001, retry_cap_s=0.001, **queue)
    app = build(make_config(fleet, pin=True, serving=serving))
    router = app.state.router
    two_builds(router, ["p0", "d0"])
    client = await connect(app)
    held = asyncio.Event()
    engines.queue("p0", held)

    sent = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await engines.arrived(1)
    router.scheduler.eject("d0", "liveness")
    held.set()
    response = await asyncio.wait_for(sent, 5)

    assert response.status_code == 200
    [row] = journal()
    assert (row["attempts"], row["prefill_iid"], row["decode_iid"]) == (2, "p1", "d1")
    assert row["attempt_failures"][0]["error_type"] == "NoBuildDecode"


async def test_retry_skips_build_whose_decode_engine_failed(
    build, connect, make_config, engines, journal
):
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("p2", Role.PREFILL)]
    fleet += [("d0", Role.DECODE), ("d1", Role.DECODE)]
    serving = ServingPolicy(retry_base_s=0.001, retry_cap_s=0.001)
    app = build(make_config(fleet, pin=True, serving=serving))
    two_builds(app.state.router, ["p0", "p1", "d0"])
    client = await connect(app)
    engines.queue("d0", (500, "boom"))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 200
    [row] = journal()
    assert (row["attempts"], row["prefill_iid"], row["decode_iid"]) == (2, "p2", "d1")


async def test_decode_seat_check_counts_build_of_prefill_engine(
    build, connect, make_config, journal
):
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)]
    app = build(make_config(fleet, pin=True, admission="predictive"))
    router = app.state.router
    two_builds(router, ["p1", "d1"])
    router.scheduler.eject("p0", "liveness")
    router.sequence_limits["d1"] = 1
    resident = Request("r0", 100, Phase.DECODE, prefill_instance="p1", wanted_len=4000)
    router.monitor.dispatched("d1", resident)
    client = await connect(app)

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 429
    assert journal()[0]["attempt_failures"][0]["reason"] == "slot_wait"
