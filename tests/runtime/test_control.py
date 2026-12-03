"""Tests for the control token, the router lease setup and the start as primary or standby."""

from __future__ import annotations

import asyncio
import math
import socket

import pytest

from narwhal.runtime.control import Standby, router_lease, take_control
from narwhal.runtime.control_token import (
    ROUTER_TOKEN_ENV,
    authorized,
    headers,
    read_token,
    signature_matches,
    token_problem,
)
from narwhal.runtime.lease import FileLease, LeaseOptions, holder_router
from narwhal.runtime.listeners import check_engine_bind


@pytest.mark.parametrize(
    ("token", "valid"),
    [
        pytest.param("ab" * 32, True, id="64-hex"),
        pytest.param("Z" * 43, True, id="43-base64url"),
        pytest.param("ab" * 31, False, id="62-hex"),
        pytest.param("Z" * 42, False, id="42-base64url"),
        pytest.param("Z" * 42 + "+", False, id="base64-plus"),
        pytest.param("", False, id="empty"),
    ],
)
def test_token_problem_accepts_only_32_random_bytes(token, valid):
    assert (token_problem(token) is None) is valid


def test_read_token_names_the_variable_it_reads(token):
    assert read_token({ROUTER_TOKEN_ENV: token}) == token
    with pytest.raises(ValueError, match="MY_TOKEN"):
        read_token({}, "MY_TOKEN")


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (headers("ab" * 32)["Authorization"], True),
        ("bearer " + "ab" * 32, True),
        ("Basic " + "ab" * 32, False),
        ("Bearer " + "cd" * 32, False),
        (None, False),
    ],
    ids=["bearer", "lowercase-scheme", "basic", "other-token", "missing"],
)
def test_authorized_accepts_the_token_as_a_bearer_credential(header, expected):
    assert authorized(header, "ab" * 32) is expected


@pytest.mark.parametrize(
    ("given", "expected"), [("sha256=1", True), ("sha256=2", False), (None, False), ("é", False)]
)
def test_signature_matches_compares_ascii_signatures(given, expected):
    assert signature_matches(given, "sha256=1") is expected


def test_standby_claiming_first_needs_a_peer():
    with pytest.raises(ValueError, match="standby_of"):
        Standby(claim_first=True)


@pytest.fixture
def file_lease(tmp_path, clock):
    """File lease of router-a with a 5 s TTL."""
    return FileLease(tmp_path / "router.lease", "router-a:1", 5.0, monotonic_clock=clock)


@pytest.mark.parametrize(
    ("given", "options", "standby", "match"),
    [
        pytest.param(True, {"path": "/l"}, {}, "give one of", id="lease-and-path"),
        pytest.param(True, {"witness": "/w"}, {}, "lease_witness", id="lease-and-witness"),
        pytest.param(False, {}, {"peer": "http://b"}, "shared", id="standby-without-lease"),
        pytest.param(True, {"renew_interval_s": 0.0}, {}, "renew_interval", id="zero-interval"),
        pytest.param(True, {}, {"probe_interval_s": math.nan}, "probe", id="nan-probe"),
        pytest.param(True, {}, {"probe_interval_s": 0.0}, "probe", id="zero-probe"),
        pytest.param(True, {}, {"max_handoff_age_s": 0.0}, "handoff_age", id="zero-age"),
        pytest.param(True, {}, {"takeover_after": 0}, "takeover_after", id="zero-takeover"),
    ],
)
def test_router_lease_refuses_conflicting_or_out_of_range_settings(
    file_lease, token, given, options, standby, match
):
    lease = file_lease if given else None

    with pytest.raises(ValueError, match=match):
        router_lease(lease, LeaseOptions(**options), Standby(**standby), "router-a", token)


def test_router_lease_returns_the_given_lease(file_lease, token):
    assert router_lease(file_lease, LeaseOptions(), Standby(), "router-a", token) is file_lease


def test_router_lease_builds_the_lease_the_options_name_for_this_router(tmp_path, token):
    options = LeaseOptions(path=str(tmp_path / "router.lease"))

    lease = router_lease(None, options, Standby(peer="http://b:8000"), "router-a", token)

    assert isinstance(lease, FileLease)
    assert holder_router(lease.holder) == "router-a"


async def stop(tasks: list[asyncio.Task]) -> None:
    """Cancel the control tasks and wait for them."""
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.anyio
async def test_take_control_claims_the_lease_and_starts_its_renewal(router, file_lease, token):
    router.lease = file_lease

    tasks = await take_control(
        router, Standby(), renew_interval_s=1.0, token=token, on_lost=lambda: None
    )

    assert (router.standby, router.lease_epoch, router.lease_holder) == (False, 1, "router-a:1")
    assert len(tasks) == 1
    await stop(tasks)


@pytest.mark.anyio
async def test_take_control_blocks_a_router_that_finds_the_lease_held(
    router, file_lease, tmp_path, token
):
    FileLease(tmp_path / "router.lease", "router-b:1", 5.0).claim()
    router.lease = file_lease

    tasks = await take_control(
        router, Standby(), renew_interval_s=1.0, token=token, on_lost=lambda: None
    )

    assert router.standby
    assert router.failover_blocked == "lease held by another router"
    await stop(tasks)


@pytest.mark.anyio
async def test_take_control_reports_an_unavailable_lease_store(router, tmp_path, token):
    router.lease = FileLease(tmp_path / "missing" / "router.lease", "router-a:1", 5.0)

    tasks = await take_control(
        router, Standby(), renew_interval_s=1.0, token=token, on_lost=lambda: None
    )

    assert router.failover_blocked.startswith("lease unavailable")
    await stop(tasks)


@pytest.mark.anyio
@pytest.mark.parametrize("claim_first", [False, True], ids=["standby", "claim-first-lost"])
async def test_take_control_shadows_the_peer_as_a_standby(
    router, file_lease, tmp_path, token, claim_first
):
    FileLease(tmp_path / "router.lease", "router-b:1", 5.0).claim()
    router.lease = file_lease
    standby = Standby(peer="http://router-b:8000", claim_first=claim_first)

    tasks = await take_control(
        router, standby, renew_interval_s=1.0, token=token, on_lost=lambda: None
    )

    assert router.standby
    assert router.failover_blocked == ""
    assert len(tasks) == 2
    await stop(tasks)


def test_engine_bind_check_refuses_a_port_in_use():
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)

        with pytest.raises(OSError, match="in use"):
            check_engine_bind("127.0.0.1", taken.getsockname()[1])
