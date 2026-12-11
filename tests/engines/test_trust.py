"""Tests for the process checks that guard the engine key."""

from __future__ import annotations

import errno
import os

import httpx
import pytest

from narwhal.engines.engine_key import EngineKey
from narwhal.engines.trust import (
    CONNECTED,
    EngineTrust,
    FirstStartTrust,
    check_process,
    connection_hooks,
    on_connect,
)
from narwhal.engines.wire import local_failure

from .conftest import STARTED, routes, vllm_routes

URL = "http://e0:8000"


class Connection:
    """Fake connection that records its close."""

    closed = False

    async def aclose(self) -> None:
        """Record the close."""
        self.closed = True


def reader(*starts: float):
    """Process start reader that returns each start in turn."""
    pending = list(starts)

    async def read(url: str) -> float:
        return pending.pop(0)

    return read


def test_a_configured_member_is_trusted_for_any_process():
    trust = EngineTrust(attested=False, configured=[URL + "/"])

    trust.revoke(URL)

    assert (trust.allows(URL), trust.start(URL), trust.observe(URL, 5.0)) == (True, None, True)
    trust.forget(URL)
    assert trust.allows(URL) is False


def test_an_attested_member_is_trusted_for_its_verified_process_only():
    trust = EngineTrust(attested=True, configured=[URL])
    assert trust.allows(URL) is False

    trust.grant(URL, 5.0)

    assert (trust.observe(URL, 5.0), trust.start(URL)) == (True, 5.0)
    assert trust.observe(URL, 6.0) is False
    trust.grant(URL, 6.0)
    trust.revoke(URL)
    assert trust.allows(URL) is False


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("granted", "live", "detail"),
    [(5.0, 6.0, "started at 6.0"), (None, 5.0, "started at 5.0")],
    ids=["restarted", "never-granted"],
)
async def test_check_process_refuses_an_engine_running_another_process(granted, live, detail):
    trust = EngineTrust(attested=True)
    if granted is not None:
        trust.grant(URL, granted)

    with pytest.raises(httpx.ConnectError, match=detail):
        await check_process(URL, trust, reader(live))


@pytest.mark.anyio
async def test_check_process_refuses_an_engine_whose_identity_is_unreadable():
    async def unreadable(url: str) -> float:
        raise ValueError("no metrics")

    with pytest.raises(httpx.ConnectError, match="no metrics"):
        await check_process(URL, EngineTrust(attested=True), unreadable)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("number", "raised"),
    [(errno.EMFILE, httpx.ConnectError), (errno.ENOENT, FileNotFoundError)],
    ids=["out-of-descriptors", "missing-file"],
)
async def test_check_process_turns_only_a_local_operating_system_error_into_a_refusal(
    number, raised
):
    async def unreadable(url: str) -> float:
        raise OSError(number, os.strerror(number))

    with pytest.raises(raised) as caught:
        await check_process(URL, EngineTrust(attested=True), unreadable)

    assert local_failure(caught.value) is (number == errno.EMFILE)


@pytest.mark.anyio
async def test_on_connect_closes_a_new_connection_that_fails_the_check():
    async def refuse() -> None:
        raise httpx.ConnectError("other process")

    connection = Connection()
    trace = on_connect(refuse)

    await trace("http11.send_request_headers.started", {})
    with pytest.raises(httpx.ConnectError):
        await trace(CONNECTED, {"return_value": connection})

    assert connection.closed is True


@pytest.mark.anyio
async def test_connection_hooks_attach_the_check_to_each_request():
    checked: list[bool] = []

    async def check() -> None:
        checked.append(True)

    request = httpx.Request("GET", URL)
    [hook] = connection_hooks(check)["request"]
    await hook(request)
    await request.extensions["trace"](CONNECTED, {"return_value": Connection()})

    assert checked == [True]


def test_first_start_trust_maps_a_request_url_to_its_engine():
    trust = FirstStartTrust(["http://e0:80/api", "https://e1"], reader())

    assert trust.engine(httpx.URL("http://e0/api/v1/x")) == "http://e0:80/api"
    assert trust.engine(httpx.URL("https://e1:443/")) == "https://e1"
    assert trust.engine(httpx.URL("http://e0/apix")) is None
    assert trust.engine(httpx.URL("http://e1/")) is None


@pytest.mark.anyio
async def test_first_start_trust_holds_the_first_process_it_reads():
    trust = FirstStartTrust([URL], reader(5.0, 6.0))
    trust.revoke(URL)

    assert (await trust.process_start(URL), await trust.process_start(URL)) == (5.0, 6.0)
    assert (trust.start(URL), trust.allows(URL), trust.allows("http://e9")) == (5.0, True, False)


@pytest.mark.anyio
async def test_a_checked_transport_refuses_an_engine_connection_after_a_restart():
    traces: dict[str, object] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        traces[request.url.host] = request.extensions.get("trace")
        return httpx.Response(200)

    trust = FirstStartTrust([URL], reader(5.0, 6.0))
    async with httpx.AsyncClient(transport=trust.transport(httpx.MockTransport(handle))) as client:
        await client.get(URL + "/v1/x")
        await client.get("http://other/")
    trace = traces["e0"]
    await trace(CONNECTED, {"return_value": Connection()})

    with pytest.raises(httpx.ConnectError, match="first checked"):
        await trace(CONNECTED, {"return_value": Connection()})
    assert traces["other"] is None


@pytest.mark.anyio
async def test_an_engine_key_without_a_configured_key_sends_nothing(fleet):
    key = EngineKey(fleet)
    inner = routes({})

    async with key.client(transport=inner) as client:
        assert "authorization" not in client.headers
    assert (key.hooks(), key.transport(inner), key.engine_options()) == (
        None,
        inner,
        {"trust": None, "process_start": None},
    )


@pytest.mark.anyio
async def test_an_engine_key_reads_each_engine_process_without_the_key(fleet, monkeypatch):
    monkeypatch.setenv("NARWHAL_TEST_KEY", "secret")
    fleet.engine_api_key_env = "NARWHAL_TEST_KEY"
    seen: list[str | None] = []

    def metrics(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, text=f"process_start_time_seconds {STARTED}\n")

    key = EngineKey(fleet, transport=routes(vllm_routes(**{"/metrics": metrics})))
    options = key.engine_options()

    assert await options["process_start"]("http://e1:8000/") == STARTED
    assert seen == [None]
    assert key.client(transport=routes({})).headers["authorization"] == "Bearer secret"
    assert "request" in key.hooks()
