"""Tests for the router drain check before a sweep."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from narwhal.config import EngineSpec
from narwhal.contracts import LIFECYCLE, MEMBERSHIP, versioned
from narwhal.profiling.probe.drain import refuse_undrained

ROUTER = "http://127.0.0.1:9000/"
DRAINED = {"state": "drained", "ready_to_stop": True}
ENGINES = [EngineSpec("e0", "http://127.0.0.1:8000"), EngineSpec("e1", "http://127.0.0.1:8001")]
TOKEN = "ab" * 32


@pytest.fixture(autouse=True)
def token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control token of the router in the environment."""
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)


def router(
    records: dict[str, Any],
    members: list[tuple[str, str]],
    *,
    controls: bool = True,
    status: int = 200,
    body: Any = None,
) -> httpx.MockTransport:
    """Mock router that serves a membership document and a lifecycle document."""
    membership = versioned(MEMBERSHIP, {"engines": [{"iid": i, "url": u} for i, u in members]})
    lifecycle = versioned(LIFECYCLE, {"router": {"controls_fleet": controls}, "engines": records})

    def handle(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401)
        if status != 200:
            return httpx.Response(status, json=body)
        document = membership if request.url.path == "/narwhal/engines" else lifecycle
        return httpx.Response(200, json=document)

    return httpx.MockTransport(handle)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "record",
    [
        DRAINED,
        {"state": "blocked", "accepts_new": False, "resident": {"r": 0}, "pending_handoffs": 0},
    ],
    ids=["drained", "blocked-idle"],
)
async def test_held_members_pass_the_check(routed, record):
    routed(router({"e0": record, "e1": record}, [(s.iid, s.url) for s in ENGINES]))
    await refuse_undrained(ROUTER, ENGINES, {"e0"}, 1.0)


@pytest.mark.anyio
async def test_an_engine_outside_the_membership_passes_and_is_named(routed, capsys):
    routed(router({"e0": DRAINED}, [("e0", ENGINES[0].url)]))

    await refuse_undrained(ROUTER, ENGINES, {"e0"}, 1.0)

    assert "has no member with the ID or URL of: e1" in capsys.readouterr().out


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("record", "state"),
    [
        ({"state": "active"}, "active"),
        ({"state": "drained", "ready_to_stop": False}, "drained"),
        ({"state": "blocked", "accepts_new": False, "resident": {"r": 1}}, "blocked"),
        (None, "unknown"),
    ],
    ids=["active", "draining", "blocked-busy", "no-record"],
)
async def test_a_serving_peer_fails_the_check_with_its_state(routed, record, state):
    routed(router({"e0": DRAINED, "e1": record}, [(s.iid, s.url) for s in ENGINES]))

    with pytest.raises(RuntimeError, match=rf"peer e1 is {state}\.") as raised:
        await refuse_undrained(ROUTER, ENGINES, {"e0"}, 1.0)

    assert "http://127.0.0.1:9000 has not drained" in str(raised.value)
    assert "a fleet file that lists that engine" in str(raised.value)


@pytest.mark.anyio
async def test_a_member_matches_an_engine_by_a_shared_address(routed):
    routed(router({"r0": {"state": "active"}}, [("r0", "http://localhost:8000")]))

    with pytest.raises(RuntimeError, match=r"e0 \(router member r0\) is active"):
        await refuse_undrained(ROUTER, ENGINES, {"e0", "e1"}, 1.0)


@pytest.mark.anyio
async def test_a_colocated_failure_leaves_out_the_spare_engine_hint(routed):
    routed(router({"e1": {"state": "active"}}, [("e1", ENGINES[1].url)]))

    with pytest.raises(RuntimeError) as raised:
        await refuse_undrained(ROUTER, ENGINES, {"e0"}, 1.0, colocated=True, action="measure")

    assert str(raised.value).startswith("refusing to measure")
    assert "fleet file" not in str(raised.value)


def unreachable(request: httpx.Request) -> httpx.Response:
    """Fail a request with a connection error."""
    raise httpx.ConnectError("down", request=request)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("transport", "message"),
    [
        (router({}, [], controls=False), "does not control the fleet"),
        (
            router({}, [], status=503, body={"error": {"message": "standby", "reason": "lease"}}),
            r"HTTP 503: standby \(lease\)",
        ),
        (router({}, [], status=404, body=[]), r"HTTP 404$"),
        (httpx.MockTransport(lambda r: httpx.Response(200, json={})), "cannot read .*schema"),
        (
            httpx.MockTransport(unreachable),
            "cannot read .*ConnectError",
        ),
    ],
    ids=["standby-router", "refusal", "not-found", "invalid", "unreachable"],
)
async def test_an_unusable_router_fails_the_check(routed, transport, message):
    routed(transport)
    with pytest.raises(RuntimeError, match=message):
        await refuse_undrained(ROUTER, ENGINES, {"e0"}, 1.0)


@pytest.mark.anyio
async def test_the_check_needs_the_control_token(routed, monkeypatch):
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN")
    routed(router({"e0": DRAINED}, [("e0", ENGINES[0].url)]))

    with pytest.raises(ValueError, match="NARWHAL_ROUTER_TOKEN"):
        await refuse_undrained(ROUTER, ENGINES, {"e0"}, 1.0)
