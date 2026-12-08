"""Tests for the ejections and probes that follow failed engine legs."""

from __future__ import annotations

import asyncio

import anyio
import pytest

from narwhal.runtime.monitoring import run_controller
from narwhal.serving.policy import ServingPolicy
from narwhal.types import Role

from .conftest import HANG

pytestmark = pytest.mark.anyio

PROMPT = {"prompt": "hi", "max_tokens": 4}
TWO_DECODES = [("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)]


@pytest.fixture
async def fleet(build, connect, make_config):
    """Client and router of a fleet with two decode engines that ejects after one failure."""
    cfg = make_config(TWO_DECODES, eject_after=1, serving=ServingPolicy(max_attempts=1))
    app = build(cfg)
    return await connect(app), app.state.router


async def probed(client, router):
    """Probe counts in the state document once the running probes finish."""
    await asyncio.gather(*router.verifier.tasks)
    return (await client.get("/narwhal/state")).json()["breaker"]["probes"]


async def test_a_refused_connection_ejects_the_engine(fleet, engines):
    client, _ = fleet
    engines.refused.add("d0")

    await client.post("/v1/completions", json=PROMPT)

    assert (await client.get("/narwhal/state")).json()["ejected"] == ["d0"]
    assert (await client.get("/health")).json()["available_instances"] == 2


@pytest.mark.parametrize(
    ("health", "outcome", "ejected"),
    [((200, {}), "passed", []), ((503, {}), "failed", ["d0"])],
    ids=["healthy", "unhealthy"],
)
async def test_an_overloaded_leg_runs_a_health_probe(fleet, engines, health, outcome, ejected):
    client, router = fleet
    engines.queue("d0", (429, "busy"))
    engines.queue("d0/health", health)

    await client.post("/v1/completions", json=PROMPT)

    probes = await probed(client, router)
    assert [(p["iid"], p["kind"], p["outcome"]) for p in probes] == [
        ("d0", "verify_health", outcome)
    ]
    assert (await client.get("/narwhal/state")).json()["ejected"] == ejected


@pytest.mark.parametrize(
    ("probe", "outcome", "ejected"),
    [
        ((), "passed", []),
        (((500, "still broken"),), "failed", ["d0"]),
    ],
    ids=["recovered", "broken"],
)
async def test_an_engine_error_runs_an_inference_probe_through_a_producer(
    fleet, engines, probe, outcome, ejected
):
    client, router = fleet
    engines.queue("d0", (500, "boom"), *probe)

    await client.post("/v1/completions", json=PROMPT)

    [row] = await probed(client, router)
    assert (row["iid"], row["kind"], row["outcome"]) == ("d0", "verify_inference", outcome)
    assert (await client.get("/narwhal/state")).json()["ejected"] == ejected


async def test_a_failed_probe_keeps_the_last_engine_of_its_role_live(
    build, connect, make_config, engines
):
    cfg = make_config(pin=True, eject_after=1, serving=ServingPolicy(max_attempts=1))
    app = build(cfg)
    client, router = await connect(app), app.state.router
    engines.queue("d0", (500, "boom"), (500, "still broken"))

    await client.post("/v1/completions", json=PROMPT)

    [row] = await probed(client, router)
    assert row["outcome"] == "failed"
    assert (await client.get("/health")).json()["available_instances"] == 2


async def test_a_failed_producer_leg_runs_a_probe_through_a_consumer(
    build, connect, make_config, engines
):
    cfg = make_config(
        [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE)],
        eject_after=1,
        serving=ServingPolicy(max_attempts=1),
    )
    app = build(cfg)
    client, router = await connect(app), app.state.router
    engines.queue("p0", (500, "boom"))

    await client.post("/v1/completions", json=PROMPT)

    [row] = await probed(client, router)
    assert (row["iid"], row["outcome"]) == ("p0", "passed")


@pytest.fixture
def sglang(build, connect, make_config):
    """Return a function that connects to an SGLang fleet with the given roles."""

    async def start(roles, **options):
        specs = [(iid, Role(role)) for iid, role in roles.items()]
        app = build(make_config(specs, backend="sglang", connector="mooncake", **options))
        return await connect(app), app.state.router

    return start


async def occupy(client, router, donors, settled):
    """Start one request on each donor and return the requests."""
    switching = router.scheduler.availability.switching
    requests = []
    for donor in donors:
        others = set(donors) - {donor}
        switching |= others
        requests.append(asyncio.create_task(client.post("/v1/completions", json=PROMPT)))
        await settled(len(requests))
        switching -= others
    return requests


SPARE_PREFILL = {"p0": "prefill", "p1": "prefill", "d0": "decode"}
SPARE_DECODE = {"p0": "prefill", "d0": "decode", "d1": "decode"}


@pytest.mark.parametrize(
    ("roles", "lost"),
    [
        pytest.param(SPARE_PREFILL, "d0", id="decode"),
        pytest.param(SPARE_DECODE, "p0", id="prefill"),
    ],
)
async def test_a_lost_role_frees_the_engines_of_requests_without_output(
    sglang, engines, roles, lost
):
    client, router = await sglang(roles)
    for iid in (*roles, lost):
        engines.queue(iid, HANG)
    donors = [inst for iid, inst in router.monitor.instances.items() if iid != lost]
    requests = await occupy(
        client, router, [inst.iid for inst in donors], lambda count: engines.arrived(2 * count)
    )
    assert all(inst.prefill or inst.decode for inst in donors)

    router.scheduler.eject(lost, "liveness")
    run_controller(router)

    responses = await asyncio.wait_for(asyncio.gather(*requests), 1.0)
    assert all(response.status_code >= 500 for response in responses)
    assert not any(inst.prefill or inst.decode for inst in donors)


async def test_a_request_stays_on_a_lost_engine_while_another_engine_can_take_over(sglang, engines):
    client, router = await sglang(SPARE_PREFILL)
    answer = asyncio.Event()
    engines.queue("d0", answer)
    request = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await engines.arrived(2)

    router.scheduler.eject("d0", "liveness")
    router.free_role_donors()
    answer.set()

    assert (await asyncio.wait_for(request, 1.0)).status_code == 200


@pytest.mark.parametrize("cause", ["drift", "liveness"])
async def test_a_request_stays_on_an_ejected_engine_when_no_role_needs_a_donor(
    fleet, engines, cause
):
    client, router = fleet
    answer = asyncio.Event()
    engines.queue("d0", answer)
    request = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    while not engines.legs("d0"):
        await engines.arrived(len(engines.requests) + 1)

    router.scheduler.eject("d0", cause)
    router.free_role_donors()
    answer.set()

    assert (await request).status_code == 200
    assert not engines.legs("d1")


@pytest.mark.parametrize("lost", [True, False], ids=["ejected", "refreshing"])
async def test_a_request_waits_for_a_seat_only_while_a_decode_engine_remains(sglang, engines, lost):
    serving = ServingPolicy(queue_capacity=4, queue_timeout_s=60.0)
    client, router = await sglang(SPARE_PREFILL, serving=serving)
    router.sequence_limits["d0"] = 1
    answer = asyncio.Event()
    for iid in ("p0", "p1", "d0"):
        engines.queue(iid, HANG if lost else answer)
    requests = await occupy(
        client, router, ["p0", "p1"], lambda count: anyio.wait_all_tasks_blocked()
    )
    prefills = [router.monitor.instances[iid].prefill for iid in ("p0", "p1")]
    assert [len(prefill) for prefill in prefills] == [1, 1]

    if lost:
        router.scheduler.eject("d0", "liveness")
        run_controller(router)
    else:
        router.scheduler.availability.switching.add("d0")
    router.dispatcher.notify()
    await anyio.wait_all_tasks_blocked()
    router.scheduler.availability.switching.discard("d0")
    answer.set()
    router.dispatcher.notify()

    responses = await asyncio.wait_for(asyncio.gather(*requests), 1.0)
    assert [response.status_code >= 500 for response in responses] == [lost, lost]
    assert not any(prefills)
