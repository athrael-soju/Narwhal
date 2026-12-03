"""Tests for the router lease held on a witness server."""

from __future__ import annotations

import httpx
import pytest

from narwhal.runtime.lease import LeaseError
from narwhal.runtime.witness import (
    NONCE_HEADER,
    SIGNATURE_HEADER,
    Gate,
    StateFile,
    answer_signature,
)
from narwhal.runtime.witness_lease import WitnessLease, check_settings, check_url

URL = "http://witness:8470"
TTL = 5.0
MARGIN = 1.0


@pytest.fixture
def gate(token, wall) -> Gate:
    """Witness gate on the fake wall clock."""
    return Gate(token, wall_clock=wall)


@pytest.fixture
def make_witness_lease(witness, gate, witness_transport, token, clock, wall):
    """Make a witness lease that reaches the witness in process."""

    def make(holder="router-a:1", transport=None, **options) -> WitnessLease:
        return WitnessLease(
            URL,
            holder,
            TTL,
            options.pop("token", token),
            safety_margin_s=MARGIN,
            transport=transport or witness_transport(witness, gate),
            wall_clock=wall,
            monotonic_clock=clock,
            **options,
        )

    return make


class Switch(httpx.BaseTransport):
    """Transport that fails every request while it is down."""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self.inner = inner
        self.down = False

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Pass the request on, or raise ConnectError while down."""
        if self.down:
            raise httpx.ConnectError("witness unreachable", request=request)
        return self.inner.handle_request(request)


@pytest.mark.parametrize(
    "url",
    [
        "https://witness:8470",
        "http://witness",
        "http://witness:port",
        "http://witness:8470/lease",
        "http://witness:8470?a=1",
        "http://user@witness:8470",
        "http://:8470",
    ],
)
def test_check_url_refuses_anything_but_an_http_origin(url):
    with pytest.raises(ValueError, match="http://HOST:PORT"):
        check_url(url)


def test_check_url_returns_the_origin_without_a_trailing_slash():
    assert check_url("http://witness:8470/") == URL


@pytest.mark.parametrize(
    ("ttl", "margin", "match"),
    [(float("inf"), 1.0, "ttl"), (5.0, 0.0, "safety margin"), (5.0, 5.0, "safety margin")],
    ids=["infinite-ttl", "zero-margin", "margin-equal-to-ttl"],
)
def test_check_settings_refuses_a_timing_the_lease_cannot_fence_on(ttl, margin, match):
    with pytest.raises(ValueError, match=match):
        check_settings(ttl, margin)


def test_lease_refuses_an_empty_holder(token):
    with pytest.raises(ValueError, match="holder"):
        WitnessLease(URL, "", TTL, token)


def test_claim_takes_the_next_epoch_and_is_valid_until_its_deadline(make_witness_lease, clock):
    lease = make_witness_lease()

    assert lease.claim()

    assert (lease.epoch, lease.owned) == (5, True)
    clock.advance(TTL - MARGIN - 0.01)
    assert lease.valid()
    clock.advance(0.01)
    assert not lease.valid()


def test_claim_is_refused_while_another_router_holds_the_lease(make_witness_lease):
    make_witness_lease("router-a:1").claim()
    other = make_witness_lease("router-b:1")

    assert not other.claim()
    assert not other.owned


def test_renew_moves_the_deadline_from_when_it_was_sent(make_witness_lease, clock):
    lease = make_witness_lease()
    lease.claim()
    clock.advance(3.0)

    assert lease.renew()

    clock.advance(TTL - MARGIN - 0.01)
    assert lease.valid()


def test_renew_fences_once_another_router_claimed_the_expired_lease(make_witness_lease, clock):
    lease = make_witness_lease("router-a:1")
    lease.claim()
    clock.advance(TTL)
    make_witness_lease("router-b:1").claim()

    assert not lease.renew()
    assert not lease.owned


def test_renew_keeps_serving_through_an_unreachable_witness_until_the_deadline(
    make_witness_lease, witness, gate, witness_transport, clock
):
    switch = Switch(witness_transport(witness, gate))
    lease = make_witness_lease(transport=switch)
    lease.claim()
    switch.down = True

    clock.advance(TTL - MARGIN - 0.01)
    assert lease.renew()
    clock.advance(0.01)
    assert not lease.renew()
    assert not lease.owned


def test_release_frees_the_lease_for_another_router_at_once(make_witness_lease):
    lease = make_witness_lease("router-a:1")
    lease.claim()

    lease.release()

    assert not lease.owned
    other = make_witness_lease("router-b:1")
    assert other.claim()
    assert other.epoch == 6


def test_release_tolerates_an_unreachable_witness(
    make_witness_lease, witness, gate, witness_transport
):
    switch = Switch(witness_transport(witness, gate))
    lease = make_witness_lease(transport=switch)
    lease.claim()
    switch.down = True

    lease.release()

    assert not lease.owned


def test_read_reports_the_holder_and_an_expiry_on_the_router_clock(make_witness_lease, wall):
    make_witness_lease("router-a:1").claim()

    record = make_witness_lease("router-b:1").read()

    assert (record.epoch, record.holder, record.expires_at) == (5, "router-a:1", wall.now + TTL)


def test_read_of_a_witness_that_never_granted_a_lease_returns_none(
    make_witness, tmp_path, make_witness_lease, gate, witness_transport, clock
):
    fresh = make_witness(StateFile(tmp_path / "new.json"), max_ttl_s=10.0)
    clock.advance(10.0)

    assert make_witness_lease(transport=witness_transport(fresh, gate)).read() is None


def test_read_counts_a_start_hold_as_a_held_lease(
    make_witness, tmp_path, make_witness_lease, gate, witness_transport, wall
):
    fresh = make_witness(StateFile(tmp_path / "new.json"), max_ttl_s=10.0)

    record = make_witness_lease(transport=witness_transport(fresh, gate)).read()

    assert (record.epoch, record.holder, record.expires_at) == (0, "", wall.now + 10.0)


def test_a_claim_after_a_lost_state_file_continues_from_the_epoch_the_router_saw(
    make_witness_lease, make_witness, witness, tmp_path, gate, witness_transport, clock
):
    switch = Switch(witness_transport(witness, gate))
    lease = make_witness_lease(transport=switch)
    lease.claim()
    lease.release()
    restarted = make_witness(StateFile(tmp_path / "new.json"), max_ttl_s=10.0)
    switch.inner = witness_transport(restarted, gate)
    clock.advance(10.0)

    assert lease.claim()
    assert lease.epoch == 6


def test_an_answer_without_the_token_signature_is_refused(make_witness_lease, gate, witness):
    lease = make_witness_lease(token="cd" * 32)

    with pytest.raises(LeaseError, match="NARWHAL_ROUTER_TOKEN"):
        lease.claim()

    assert not lease.owned


def test_a_router_behind_a_restarted_witness_signs_from_its_start(
    make_witness_lease, witness, token, witness_transport, wall
):
    ahead = Gate(token, wall_clock=lambda: wall.now + 5.0)
    lease = make_witness_lease(transport=witness_transport(witness, ahead))

    assert lease.claim()
    assert lease.renew()


@pytest.mark.parametrize(
    ("status", "body"),
    [(503, b'{"error": "disk"}'), (200, b"[1]"), (200, b"not json"), (200, b'{"epoch": -1}')],
    ids=["unavailable", "json-list", "no-json", "invalid-epoch"],
)
def test_claim_raises_on_an_answer_it_cannot_use(make_witness_lease, token, status, body):
    def answer(request: httpx.Request) -> httpx.Response:
        nonce = request.headers[NONCE_HEADER]
        signature = answer_signature(token, status, body, nonce)
        return httpx.Response(status, content=body, headers={SIGNATURE_HEADER: signature})

    lease = make_witness_lease(transport=httpx.MockTransport(answer))

    with pytest.raises(LeaseError, match="witness"):
        lease.claim()

    assert not lease.owned


def test_claim_raises_when_the_witness_is_unreachable(
    make_witness_lease, witness, gate, witness_transport
):
    switch = Switch(witness_transport(witness, gate))
    switch.down = True
    lease = make_witness_lease(transport=switch)

    with pytest.raises(LeaseError, match="cannot reach"):
        lease.claim()
