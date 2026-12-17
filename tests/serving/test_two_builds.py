"""Tests for serving requests while the router accepts two engine builds."""

from __future__ import annotations

import asyncio

import anyio
import httpx
import pytest

from narwhal.profiling.store import ProfileStore
from narwhal.runtime.transfer_refresh import refresh_consumers, refresh_idle_consumers
from narwhal.serving.policy import ServingPolicy
from narwhal.types import Phase, Request, Role

from .conftest import MODEL, profile

pytestmark = pytest.mark.anyio

PROMPT = {"prompt": "hi", "max_tokens": 4}


HOLDS = {
    "ejected": lambda scheduler: scheduler.eject("d0", "liveness"),
    "quarantined": lambda scheduler: scheduler.quarantine("d0", 60.0),
}


@pytest.mark.parametrize("hold", sorted(HOLDS))
@pytest.mark.parametrize(
    "queue", [{}, {"queue_capacity": 4, "queue_timeout_s": 5.0}], ids=["no-queue", "queue"]
)
async def test_decode_leg_retries_on_build_with_decode_engine(
    build, connect, make_config, engines, journal, two_builds, queue, hold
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
    HOLDS[hold](router.scheduler)
    held.set()
    response = await asyncio.wait_for(sent, 5)

    assert response.status_code == 200
    [row] = journal()
    assert (row["attempts"], row["prefill_iid"], row["decode_iid"]) == (2, "p1", "d1")
    assert row["attempt_failures"][0]["error_type"] == "NoBuildDecode"


async def test_retry_skips_build_whose_decode_engine_failed(
    build, connect, make_config, engines, journal, two_builds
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


async def test_queued_prefill_takes_build_once_its_decode_engine_returns(
    build, connect, make_config, journal, two_builds
):
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)]
    serving = ServingPolicy(queue_capacity=4, queue_timeout_s=1.0)
    app = build(make_config(fleet, pin=True, serving=serving))
    router = app.state.router
    two_builds(router, ["p1", "d1"])
    router.scheduler.eject("p0", "liveness")
    switching = router.scheduler.availability.switching
    switching.add("d1")
    client = await connect(app)

    sent = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await anyio.wait_all_tasks_blocked()
    switching.discard("d1")
    router.dispatcher.notify()
    response = await asyncio.wait_for(sent, 5)

    assert response.status_code == 200
    assert (journal()[0]["prefill_iid"], journal()[0]["decode_iid"]) == ("p1", "d1")


@pytest.mark.parametrize(
    ("pin", "ejected", "last"),
    [(True, "p0", "d1"), (False, "d1", "d0")],
    ids=["pinned", "unpinned"],
)
async def test_last_decode_engine_of_serving_build_stays_live(
    build, connect, make_config, two_builds, pin, ejected, last
):
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)]
    app = build(make_config(fleet, pin=pin))
    router = app.state.router
    two_builds(router, ["p1", "d1"])
    router.scheduler.eject(ejected, "liveness")
    client = await connect(app)

    held = router.scheduler.quarantine(last, 60.0)
    response = await client.post("/v1/completions", json=PROMPT)

    assert (held, response.status_code) == (False, 200)


async def test_lone_unpinned_decode_engine_of_build_covers_quarantine(
    build, connect, make_config, journal, two_builds
):
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)]
    app = build(make_config(fleet, pin=False))
    router = app.state.router
    two_builds(router, ["p1", "d1"])
    router.scheduler.eject("p1", "liveness")
    client = await connect(app)

    held = router.scheduler.quarantine("d0", 60.0)
    response = await client.post("/v1/completions", json=PROMPT)

    assert (held, response.status_code) == (True, 200)
    assert (journal()[0]["prefill_iid"], journal()[0]["decode_iid"]) == ("d1", "d1")


async def test_decode_seat_check_counts_build_of_prefill_engine(
    build, connect, make_config, journal, two_builds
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


async def test_full_decode_engine_of_build_waits_for_its_seat(
    build, make_config, connect, engines, journal, two_builds
):
    four = (("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    app = build(make_config(four, pin=True))
    router = app.state.router
    two_builds(router, ["p1", "d1"])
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


async def test_leg_waits_for_first_seat_of_its_build(
    build, make_config, connect, engines, two_builds
):
    fleet = (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE), ("d2", Role.DECODE))
    cfg = make_config(fleet, pin=True)
    store = ProfileStore(cfg.profiles_path, load=False)
    for iid in ("p0", "d0", "d1"):
        store.put(profile(iid))
    app = build(cfg)
    router = app.state.router
    two_builds(router, ["d2"])
    router.sequence_limits.update(d0=1, d1=1)
    client = await connect(app)
    finish = asyncio.Event()
    engines.queue("d0", finish)
    engines.queue("d1", finish)
    sent = []

    for count, tokens in enumerate((400, 4, 4), 1):
        body = {"model": MODEL, "prompt": "hi", "max_tokens": tokens}
        sent.append(asyncio.create_task(client.post("/v1/completions", json=body)))
        await asyncio.wait_for(engines.arrived(2 * count), 2)
    finish.set()
    await asyncio.gather(*sent)

    assert [len(engines.legs(iid)) for iid in ("d0", "d1", "d2")] == [1, 2, 0]


@pytest.fixture
async def sglang_builds(build, connect, make_config, two_builds):
    """Router of an SGLang fleet whose p1 and d1 run the next build."""
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL)]
    fleet += [("d0", Role.DECODE), ("d1", Role.DECODE), ("d2", Role.DECODE)]
    app = build(make_config(fleet, backend="sglang", connector="mooncake"))
    two_builds(app.state.router, ["p1", "d1"])
    await connect(app)
    return app.state.router


@pytest.mark.parametrize("suspect", ["p1", "d1"])
async def test_inference_probe_pairs_suspect_within_its_build(sglang_builds, engines, suspect):
    router = sglang_builds

    router.verifier.start(suspect, "verify_inference")
    await asyncio.gather(*router.verifier.tasks)

    probed = {host for host, path, _ in engines.requests if path == "/v1/completions"}
    assert probed == {"p1", "d1"}


async def make_stale(router, engines, *paths: tuple[str, str]) -> None:
    """Refresh every decode engine, then make the path of each producer and consumer stale."""
    router.lifecycle_transport = httpx.MockTransport(engines.http)
    for inst in router.monitor.pool(Role.DECODE):
        engines.queue(f"{inst.iid}/pd_role_switch", *[(200, {"success": True})] * 2)
        assert await router.refresh_transfer_state(inst.iid) is None
    for producer, consumer in paths:
        router.note_handoff(producer, consumer)
        engines.queue(f"{producer}/pd_role_switch", (200, {"success": True}))
        assert await router.switch_role(producer, Role.PREFILL) is None
    engines.requests.clear()


@pytest.mark.parametrize(("producer", "refreshed"), [("p0", True), ("p1", False)])
async def test_transfer_refresh_skips_producer_of_other_build(
    sglang_builds, engines, producer, refreshed
):
    router = sglang_builds
    await make_stale(router, engines, (producer, "d0"))

    await refresh_idle_consumers(router)

    assert bool(engines.legs("d0")) is refreshed


async def test_transfer_refresh_holds_consumer_of_build_without_fresh_one(sglang_builds, engines):
    router = sglang_builds
    await make_stale(router, engines, ("p0", "d0"), ("p1", "d1"))
    for iid, legs in (("d0", 1), ("d1", 2)):
        resident = router.monitor.instances[iid].decode
        resident.update({f"{iid}-{n}": Request(f"{iid}-{n}", 8) for n in range(legs)})

    refresh_consumers(router)

    assert router.transfer_refresh.held == "d1"


async def test_transfer_refresh_keeps_last_decode_engine_of_serving_build(
    build, connect, make_config, engines, two_builds
):
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("p2", Role.PREFILL)]
    fleet += [("d0", Role.DECODE), ("d1", Role.DECODE)]
    app = build(make_config(fleet, backend="sglang", connector="mooncake"))
    router = app.state.router
    two_builds(router, ["p1", "p2", "d1"])
    client = await connect(app)
    await make_stale(router, engines, ("p2", "d1"))
    for iid in ("p0", "p2"):
        router.scheduler.eject(iid, "liveness")
    # A readmission of p2 that found its path to d1 stale waits for d1's refresh.
    router.transfer_refresh.waiting.add("p2")
    router.monitor.instances["d1"].decode["r0"] = Request("r0", 8)

    refresh_consumers(router)
    response = await client.post("/v1/completions", json=PROMPT)

    assert (router.transfer_refresh.held, response.status_code) == (None, 200)
