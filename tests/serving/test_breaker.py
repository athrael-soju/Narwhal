"""Tests for the ejections and probes that follow failed engine legs."""

from __future__ import annotations

import asyncio
import logging

import anyio
import httpx
import pytest

from narwhal.config import EngineSpec
from narwhal.engines.client import EngineClient, client_options
from narwhal.engines.trust import EngineTrust
from narwhal.runtime.lifecycle.identity import exclude_refused
from narwhal.runtime.lifecycle.readmission import _Readmission, validate_readmission
from narwhal.runtime.lifecycle.records import DrainRecord
from narwhal.runtime.monitoring import run_controller
from narwhal.runtime.transfer_refresh import refresh_consumers
from narwhal.serving.policy import ServingPolicy
from narwhal.types import Request, Role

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


@pytest.fixture
async def attested_fleet(build, connect, make_config, engines):
    """Client and router of an attested fleet that holds a failed engine out for a minute."""
    cfg = make_config(TWO_DECODES, failure_quarantine_s=60.0, serving=ServingPolicy(max_attempts=1))
    app = build(cfg)
    router = app.state.router
    router.trust = EngineTrust(attested=True)
    for spec in router.membership:
        router.trust.grant(spec.url, 100.0)
    router.engines = EngineClient(
        **client_options(cfg),
        transport=httpx.MockTransport(engines.http),
        dial=engines.dial,
        trust=router.trust,
        on_refused=lambda url: exclude_refused(router, url),
    )
    return await connect(app), router


async def test_a_router_out_of_descriptors_keeps_the_engine_in_placement(
    attested_fleet, engines, journal, caplog
):
    client, router = attested_fleet
    engines.exhausted.add("d0")

    with caplog.at_level(logging.WARNING, logger="narwhal.engines"):
        failed = await client.post("/v1/completions", json=PROMPT)

    assert (failed.status_code, failed.headers["retry-after"]) == (503, "1")
    assert failed.json()["error"]["message"] == "Router could not open an engine connection"
    [row] = journal()
    assert (row["terminal"], row["reason"]) == ("failed", "local_resource")
    state = (await client.get("/narwhal/state")).json()
    assert (state["ejected"], state["quarantined"]) == ([], [])
    assert (await client.get("/health")).json()["available_instances"] == 3
    assert router.trust.allows("http://d0:8000")
    assert "kept the engines in placement" in caplog.text

    engines.exhausted.clear()

    assert (await client.post("/v1/completions", json=PROMPT)).status_code == 200


async def test_a_refused_connection_holds_an_attested_engine_out(attested_fleet, engines):
    client, router = attested_fleet
    engines.refused.add("d0")

    failed = await client.post("/v1/completions", json=PROMPT)

    assert failed.status_code == 502
    assert (await client.get("/narwhal/state")).json()["quarantined"] == ["d0"]
    assert (await client.get("/health")).json()["available_instances"] == 2
    assert not router.trust.allows("http://d0:8000")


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
    """Factory for clients of an SGLang fleet."""

    async def start(roles, **options):
        specs = [(iid, Role(role)) for iid, role in roles.items()]
        app = build(make_config(specs, backend="sglang", connector="mooncake", **options))
        return await connect(app), app.state.router

    return start


async def occupy(client, router, donors, settled):
    """Start a request on each donor engine."""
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


async def test_an_engine_that_is_changing_roles_gets_no_inference_probe(sglang, engines):
    client, router = await sglang(SPARE_PREFILL)
    engines.queue("p1", (500, "boom"))
    router.scheduler.availability.switching.add("p1")

    router.verifier.start("p1", "verify_inference")

    [row] = await probed(client, router)
    assert (row["iid"], row["outcome"]) == ("p1", "inconclusive")
    assert not engines.legs("p1")


@pytest.mark.parametrize("finished", [False, True], ids=["running", "finished"])
async def test_a_probe_that_overlaps_a_role_change_keeps_the_engine(sglang, engines, finished):
    client, router = await sglang(SPARE_PREFILL)
    answer = asyncio.Event()
    engines.queue("p1", (500, "boom"))
    engines.queue("d0", answer)

    router.verifier.start("p1", "verify_inference")
    await engines.arrived(2)
    if finished:
        router.monitor.instances["p1"].role = Role.DECODE
    else:
        router.scheduler.availability.switching.add("p1")
    answer.set()

    [row] = await probed(client, router)
    assert (row["iid"], row["outcome"]) == ("p1", "inconclusive")
    assert "p1" not in router.scheduler.ejected


@pytest.fixture
def recover(monkeypatch):
    """Function that runs a readmission handoff."""

    async def unchanged(*args):
        return True

    for check in ("_attest", "_check_target", "_identities_unchanged"):
        monkeypatch.setattr(_Readmission, check, unchanged)
    monkeypatch.setattr(_Readmission, "_policy_allows", lambda self: True)
    monkeypatch.setattr(_Readmission, "_compare_models", lambda self, loaded: None)

    async def run(router, iid="p1", **options):
        if not options:
            router.scheduler.eject(iid, "role_switch")
        return await validate_readmission(router, [iid], wave=False, **options)

    return run


async def probe_then_restart_role(router, engines, consumers):
    """Make the transfer path from p1 to each consumer stale."""
    router.lifecycle_transport = httpx.MockTransport(engines.http)
    for iid in consumers:
        engines.queue(f"{iid}/pd_role_switch", *[(200, {"success": True})] * 2)
        assert await router.refresh_transfer_state(iid) is None
    router.verifier.start("p1", "verify_inference")
    await asyncio.gather(*router.verifier.tasks)
    engines.queue("p1/pd_role_switch", (200, {"success": True}))
    assert await router.switch_role("p1", Role.PREFILL) is None
    engines.requests.clear()


async def test_recovery_uses_a_peer_without_an_old_path_to_the_engine(sglang, engines, recover):
    _, router = await sglang({**SPARE_PREFILL, "d1": "decode"})
    await probe_then_restart_role(router, engines, ["d0", "d1"])

    outcome = await recover(router)

    assert outcome.passed
    assert [host for host, path, _ in engines.requests if path == "/v1/completions"] == ["p1", "d1"]


@pytest.mark.parametrize("busy", [False, True], ids=["idle", "busy"])
async def test_recovery_continues_after_a_peer_refreshes_its_old_path(
    sglang, engines, recover, busy
):
    _, router = await sglang(SPARE_PREFILL)
    await probe_then_restart_role(router, engines, ["d0"])
    router.scheduler.eject("p0", "liveness")
    resident = router.monitor.instances["d0"].decode
    if busy:
        resident["r1"] = Request("r1", 8)

    outcome = await recover(router)
    assert outcome.failures["p1"] == ["d0 must refresh its transfer state for p1"]
    assert not outcome.fabric_only("p1")
    assert not engines.legs("p1")

    engines.queue("d0/pd_role_switch", *[(200, {"success": True})] * 2)
    if busy:
        refresh_consumers(router)
        assert router.transfer_refresh.held == "d0"
        resident.clear()
    refresh_consumers(router)
    await asyncio.gather(*router.transfer_refresh.tasks)

    assert (await recover(router)).passed


async def test_the_only_decode_engine_keeps_serving_while_an_ejected_engine_waits(
    sglang, engines, recover
):
    _, router = await sglang(SPARE_PREFILL)
    await probe_then_restart_role(router, engines, ["d0"])
    router.monitor.instances["d0"].decode["r1"] = Request("r1", 8)

    assert not (await recover(router)).passed
    refresh_consumers(router)

    assert router.transfer_refresh.held is None


@pytest.mark.parametrize("restarted", [False, True], ids=["running", "restarted-earlier"])
async def test_recovery_refreshes_the_old_path_of_the_ejected_engine(
    sglang, engines, recover, restarted
):
    _, router = await sglang(SPARE_PREFILL)
    await probe_then_restart_role(router, engines, ["d0"])
    router.lifecycle.records["p1"] = DrainRecord(
        "p1", "active", 0.0, 0.0, restart_required=restarted
    )
    router.scheduler.eject("p0", "liveness")
    router.scheduler.eject("d0", "liveness")
    engines.queue("d0/pd_role_switch", *[(200, {"success": True})] * 2)

    outcome = await recover(router, "d0")

    assert outcome.passed
    assert not engines.queued["d0/pd_role_switch"]


async def test_a_join_records_the_path_that_its_validation_opens(sglang, engines, recover):
    _, router = await sglang(SPARE_PREFILL)
    await probe_then_restart_role(router, engines, ["d0"])
    router.scheduler.eject("p1", "liveness")
    joining = EngineSpec("p2", "http://p2:8000", Role.PREFILL)

    assert (await recover(router, "p2", candidate=joining)).passed

    router.apply_membership(router.membership.joined(joining))
    engines.queue("p2/pd_role_switch", (200, {"success": True}))
    assert await router.switch_role("p2", Role.PREFILL) is None
    assert router.stale_handoff("p2", "d0")
