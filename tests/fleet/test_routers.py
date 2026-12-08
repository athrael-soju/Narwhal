"""Tests for the router client that follows the lease holder of a pair."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from narwhal.fleet.routers import NoController, RouterClient, refusal

from .conftest import HOLDER, REFUSAL, STANDBY, TOKEN


def test_a_client_needs_a_router():
    with pytest.raises(ValueError, match="at least one router"):
        RouterClient([], timeout_s=1.0)


def test_a_socket_must_reach_a_router_of_the_client(tmp_path):
    with pytest.raises(ValueError, match="http://other:8000"):
        RouterClient([HOLDER], timeout_s=1.0, sockets={"http://other:8000": tmp_path / "s"})


@pytest.mark.anyio
@pytest.mark.parametrize("url", ["http://r0:8000", "http://[::1]:8000"], ids=["name", "ipv6"])
async def test_a_router_with_a_socket_is_reached_through_it_and_never_at_its_address(
    fleet, tmp_path, url
):
    transport = httpx.MockTransport(fleet.handle)
    client = RouterClient(
        [url], timeout_s=1.0, transport=transport, sockets={url: tmp_path / "missing.sock"}
    )

    assert await client.each("/ready", 1.0) == [(url, None)]


@pytest.mark.anyio
async def test_read_finds_the_router_that_holds_the_lease_and_get_stays_with_it(fleet):
    fleet.holder = STANDBY
    client = fleet.client()

    response = await client.read("/narwhal/state", time.monotonic() + 1)
    metrics = await client.get("/metrics", 1.0)

    assert (response.status_code, client.url) == (200, STANDBY)
    assert str(metrics.request.url).startswith(STANDBY)


@pytest.mark.anyio
async def test_read_finds_the_holder_while_the_other_router_never_answers(slow_client):
    began = time.monotonic()

    response = await slow_client.read("/narwhal/state", began + 1)

    assert (response.status_code, slow_client.url) == (200, HOLDER)
    assert time.monotonic() - began < 1


@pytest.mark.parametrize("status", [401, 502])
@pytest.mark.anyio
async def test_read_waits_for_the_holder_after_an_error_of_the_other_router(fleet, status):
    failed = asyncio.Event()

    async def respond(request):
        if str(request.url).startswith(STANDBY):
            failed.set()
            return httpx.Response(status)
        await failed.wait()
        answered = asyncio.Event()
        asyncio.get_running_loop().call_later(0.02, answered.set)
        await answered.wait()
        return fleet.handle(request)

    client = RouterClient(
        [HOLDER, STANDBY],
        timeout_s=1.0,
        transport=httpx.MockTransport(respond),
        headers={"Authorization": f"Bearer {TOKEN}"},
        retry_s=0,
    )

    assert (await client.read("/narwhal/state", time.monotonic() + 1)).status_code == 200
    assert client.url == HOLDER


@pytest.mark.anyio
async def test_read_finds_a_router_that_takes_control_before_the_deadline(fleet):
    fleet.holder, fleet.down = None, {HOLDER}
    refusals = []

    def handle(request):
        if len(refusals) == 3:
            fleet.holder = STANDBY
        refusals.append(request)
        return fleet.handle(request)

    client = RouterClient(
        fleet.urls,
        timeout_s=1.0,
        transport=httpx.MockTransport(handle),
        headers={"Authorization": f"Bearer {TOKEN}"},
        retry_s=0,
    )

    assert (await client.read("/narwhal/state", time.monotonic() + 1)).status_code == 200
    assert client.url == STANDBY


@pytest.mark.anyio
async def test_read_raises_the_last_error_when_no_router_answers(fleet):
    fleet.down = set(fleet.urls)

    with pytest.raises(httpx.ConnectError):
        await fleet.client().read("/narwhal/state", time.monotonic() + 1)


@pytest.mark.anyio
@pytest.mark.parametrize("urls", [[STANDBY, HOLDER], [HOLDER]], ids=["pair", "single"])
async def test_act_sends_the_action_to_the_holder_only(fleet, urls):
    client = fleet.client(*urls)

    response = await client.act(
        "POST", "/narwhal/lifecycle/drain", time.monotonic() + 1, json={"engines": ["d0"]}
    )

    assert (response.status_code, str(response.request.url)) == (
        200,
        HOLDER + "/narwhal/lifecycle/drain",
    )
    assert len(fleet.sent) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "cause"), [(503, "shadowing"), (500, "HTTP 500")], ids=["no-holder", "server-error"]
)
async def test_act_on_a_pair_raises_no_controller_when_the_state_read_fails(fleet, status, cause):
    transport = httpx.MockTransport(
        lambda request: (
            httpx.Response(status, json=REFUSAL)
            if request.url.path == "/narwhal/state"
            else fleet.handle(request)
        )
    )
    client = RouterClient(fleet.urls, timeout_s=1.0, transport=transport, retry_s=0)

    with pytest.raises(NoController, match=cause):
        await client.act("POST", "/narwhal/lifecycle/drain", time.monotonic() + 0.02, json={})

    assert fleet.sent == []


@pytest.mark.anyio
async def test_each_asks_every_router_and_reports_one_that_does_not_answer(fleet):
    fleet.down = {STANDBY}

    answers = dict(await fleet.client().each("/ready", 1.0))

    assert answers[HOLDER].status_code == 200
    assert answers[STANDBY] is None


@pytest.mark.parametrize(
    ("response", "named"),
    [
        (httpx.Response(503, json=REFUSAL), ["HTTP 503", "control the fleet", "(shadowing)"]),
        (httpx.Response(503, json={"error": {"message": "fenced"}}), ["HTTP 503: fenced"]),
        (httpx.Response(503, text="<html>"), ["HTTP 503"]),
    ],
    ids=["with-reason", "without-reason", "no-json"],
)
def test_refusal_names_the_status_and_the_message_and_reason_the_router_gives(response, named):
    described = refusal(response)

    assert all(part in described for part in named)
