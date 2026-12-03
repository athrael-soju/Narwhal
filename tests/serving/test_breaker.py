"""Tests for the ejections and probes that follow failed engine legs."""

from __future__ import annotations

import asyncio

import pytest

from narwhal.serving.policy import ServingPolicy
from narwhal.types import Role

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
