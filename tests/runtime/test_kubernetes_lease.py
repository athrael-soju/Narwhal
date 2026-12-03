"""Tests for the router lease held on a Kubernetes Lease object."""

from __future__ import annotations

import copy

import pytest

from narwhal.runtime import kubernetes_api as k
from narwhal.runtime.kubernetes_lease import (
    HELD,
    RELEASED,
    KubernetesLease,
    check_settings,
    held_engines,
)
from narwhal.runtime.lease import LeaseError

NAME = "narwhal-router"
TTL = 5.0
MARGIN = 1.0


class Leases:
    """Fake API server that stores Lease objects with optimistic concurrency."""

    def __init__(self) -> None:
        self.objects: dict[str, dict] = {}
        self.errors: list[Exception] = []
        self.landed: list[Exception] = []
        self.version = 0
        self.unseen = 0

    def _store(self, obj) -> dict:
        self.version += 1
        stored = copy.deepcopy(dict(obj))
        stored["metadata"] = {**stored["metadata"], "resourceVersion": str(self.version)}
        stored["metadata"].setdefault("uid", "uid-1")
        self.objects[stored["metadata"]["name"]] = stored
        return copy.deepcopy(stored)

    def _check(self) -> None:
        if self.errors:
            raise self.errors.pop(0)

    def get(self, kind, name, *, namespace=None):
        """Stored Lease, or None while it is scripted as unseen."""
        self._check()
        if self.unseen:
            self.unseen -= 1
            return None
        return copy.deepcopy(self.objects.get(name))

    def create(self, kind, obj):
        """Store a new Lease, or raise Conflict when it exists."""
        self._check()
        if obj["metadata"]["name"] in self.objects:
            raise k.Conflict(409, "AlreadyExists", "exists")
        written = self._store(obj)
        if self.landed:
            raise self.landed.pop(0)
        return written

    def replace(self, kind, obj):
        """Store a Lease at its resource version, or raise Conflict when it is stale."""
        self._check()
        current = self.objects.get(obj["metadata"]["name"])
        if current is None:
            raise k.NotFound(404, "NotFound", "gone")
        if current["metadata"]["resourceVersion"] != obj["metadata"]["resourceVersion"]:
            raise k.Conflict(409, "Conflict", "stale")
        written = self._store(obj)
        if self.landed:
            raise self.landed.pop(0)
        return written

    def touch(self, **spec) -> None:
        """Change spec fields of the Lease as another writer."""
        lease = self.objects[NAME]
        self._store({**lease, "spec": {**lease["spec"], **spec}})


@pytest.fixture
def leases() -> Leases:
    """Empty fake API server."""
    return Leases()


@pytest.fixture
def make_kubernetes_lease(leases, clock, wall):
    """Make a Kubernetes lease on the fake API server and the fake clocks."""

    def make(holder="router-a:1", ttl=TTL) -> KubernetesLease:
        return KubernetesLease(
            leases,
            NAME,
            holder,
            ttl,
            safety_margin_s=MARGIN,
            wall_clock=wall,
            monotonic_clock=clock,
        )

    return make


@pytest.mark.parametrize(
    ("name", "ttl", "margin", "match"),
    [
        pytest.param("Narwhal", TTL, MARGIN, "DNS subdomain", id="uppercase-name"),
        pytest.param("a" * 254, TTL, MARGIN, "DNS subdomain", id="long-name"),
        pytest.param(NAME, 5.5, MARGIN, "whole positive", id="fractional-ttl"),
        pytest.param(NAME, 2.0**31, MARGIN, "whole positive", id="ttl-too-long"),
        pytest.param(NAME, TTL, 0.0, "safety margin", id="zero-margin"),
        pytest.param(NAME, TTL, TTL, "safety margin", id="margin-equal-to-ttl"),
    ],
)
def test_check_settings_refuses_what_a_lease_cannot_hold(name, ttl, margin, match):
    with pytest.raises(ValueError, match=match):
        check_settings(name, ttl, margin)


def lease_object(holder="router-a:1", epoch=3, annotations=None) -> dict:
    """Lease object held by router-a at epoch 3."""
    return {
        "metadata": {"name": NAME, "annotations": annotations or {}},
        "spec": {"holderIdentity": holder, "leaseTransitions": epoch},
    }


@pytest.mark.parametrize(
    ("lease", "expected"),
    [
        pytest.param(
            lease_object(annotations={HELD: '{"epoch": 3, "engines": {"d0": "drained"}}'}),
            {"d0": "drained"},
            id="current-epoch",
        ),
        pytest.param(
            lease_object(annotations={HELD: '{"epoch": 2, "engines": {"d0": "drained"}}'}),
            {},
            id="older-epoch",
        ),
        pytest.param(
            lease_object(holder="", annotations={HELD: '{"epoch": 3, "engines": {"d0": "x"}}'}),
            {},
            id="free-lease",
        ),
        pytest.param(lease_object(annotations={HELD: "{"}), {}, id="torn"),
        pytest.param(lease_object(annotations={HELD: '{"epoch": 3}'}), {}, id="no-engines"),
        pytest.param(None, {}, id="absent"),
    ],
)
def test_held_engines_reads_the_holder_annotation_for_the_current_epoch(lease, expected):
    assert held_engines(lease) == expected


def test_a_created_lease_serves_one_lease_duration_after_the_claim(
    make_kubernetes_lease, leases, clock
):
    lease = make_kubernetes_lease()

    assert lease.claim()

    assert (lease.epoch, lease.owned, lease.valid()) == (1, True, False)
    assert lease.serving_delay() == TTL
    assert leases.objects[NAME]["spec"]["holderIdentity"] == "router-a:1"
    clock.advance(3.0)
    assert lease.renew()
    clock.advance(1.99)
    assert not lease.valid()
    clock.advance(0.01)
    assert lease.valid()


def test_claim_is_refused_while_the_holder_version_is_fresh(make_kubernetes_lease, clock):
    make_kubernetes_lease("router-a:1").claim()
    other = make_kubernetes_lease("router-b:1")

    assert not other.claim()
    clock.advance(TTL - 0.01)
    assert not other.claim()
    assert not other.owned


def test_claim_takes_a_version_unchanged_for_a_lease_duration_and_serves_at_once(
    make_kubernetes_lease, leases, clock
):
    make_kubernetes_lease("router-a:1").claim()
    other = make_kubernetes_lease("router-b:1")
    other.claim()
    clock.advance(TTL)

    assert other.claim()

    assert (other.epoch, other.valid()) == (2, True)
    assert leases.objects[NAME]["spec"]["leaseTransitions"] == 2


def test_each_renewal_restarts_the_standby_wait(make_kubernetes_lease, clock):
    holder = make_kubernetes_lease("router-a:1")
    holder.claim()
    other = make_kubernetes_lease("router-b:1")
    other.claim()
    clock.advance(3.0)
    holder.renew()
    clock.advance(3.0)
    other.claim()
    clock.advance(TTL - 0.01)

    assert not other.claim()


def test_a_standby_that_saw_the_release_claims_at_once(make_kubernetes_lease, leases):
    holder = make_kubernetes_lease("router-a:1")
    holder.claim()
    other = make_kubernetes_lease("router-b:1")
    other.claim()

    holder.release()

    assert leases.objects[NAME]["spec"]["holderIdentity"] == ""
    assert leases.objects[NAME]["metadata"]["annotations"][RELEASED] == "1/router-a:1"
    assert other.claim()
    assert (other.epoch, other.serving_delay(), other.valid()) == (2, 0.0, True)


def test_a_router_that_never_saw_the_lease_held_waits_before_serving_a_free_lease(
    make_kubernetes_lease,
):
    holder = make_kubernetes_lease("router-a:1")
    holder.claim()
    holder.release()
    other = make_kubernetes_lease("router-b:1")

    assert other.claim()

    assert other.serving_delay() == TTL
    assert not other.valid()


def test_claim_refuses_a_lease_that_lasts_longer_than_the_router_ttl(make_kubernetes_lease, clock):
    make_kubernetes_lease("router-a:1", ttl=10.0).claim()
    other = make_kubernetes_lease("router-b:1")

    with pytest.raises(LeaseError, match="--lease-ttl"):
        other.claim()

    assert not other.owned


def test_claim_loses_a_creation_race(make_kubernetes_lease, leases):
    make_kubernetes_lease("router-a:1").claim()
    other = make_kubernetes_lease("router-b:1")
    leases.unseen = 1

    assert not other.claim()
    assert leases.objects[NAME]["spec"]["holderIdentity"] == "router-a:1"


def test_a_claim_whose_reply_was_lost_holds_the_lease_it_wrote(make_kubernetes_lease, leases):
    leases.landed.append(k.OutcomeUnknown(0, "OutcomeUnknown", "reply lost"))
    lease = make_kubernetes_lease()

    assert lease.claim()
    assert lease.epoch == 1


def test_a_claim_whose_write_failed_raises_lease_error(make_kubernetes_lease, leases):
    leases.errors.append(k.KubernetesError(403, "Forbidden", "no create"))
    lease = make_kubernetes_lease()

    with pytest.raises(LeaseError, match="403"):
        lease.claim()

    assert not lease.owned


def test_renew_writes_through_a_conflict_while_the_lease_stays_this_holder(
    make_kubernetes_lease, leases, clock
):
    lease = make_kubernetes_lease()
    lease.claim()
    leases.touch()
    clock.advance(3.0)

    assert lease.renew()
    clock.advance(TTL - MARGIN - 0.01)
    assert lease.valid()


@pytest.mark.parametrize(
    "lose",
    [
        pytest.param(lambda leases: leases.touch(holderIdentity="router-b:1"), id="taken"),
        pytest.param(lambda leases: leases.objects.clear(), id="deleted"),
    ],
)
def test_renew_fences_a_holder_whose_lease_was_taken_or_deleted(
    make_kubernetes_lease, leases, lose
):
    lease = make_kubernetes_lease()
    lease.claim()
    lose(leases)

    assert not lease.renew()
    assert not lease.owned


def test_renew_keeps_serving_through_an_unreachable_api_server_until_the_deadline(
    make_kubernetes_lease, leases, clock
):
    lease = make_kubernetes_lease()
    lease.claim()
    clock.advance(3.0)
    lease.renew()
    leases.errors.extend([k.Unavailable(503, "Unavailable", "down")] * 2)

    clock.advance(TTL - MARGIN - 0.01)
    assert lease.renew()
    clock.advance(0.01)
    assert not lease.renew()


def test_renew_writes_the_held_engines_for_the_fleet_controller(make_kubernetes_lease, leases):
    lease = make_kubernetes_lease()
    lease.claim()
    lease.held = {"d0": "drained"}

    lease.renew()

    assert held_engines(leases.objects[NAME]) == {"d0": "drained"}
    lease.release()
    assert HELD not in leases.objects[NAME]["metadata"]["annotations"]


def test_read_estimates_the_expiry_on_the_router_clock(make_kubernetes_lease, wall, clock):
    make_kubernetes_lease("router-a:1").claim()
    reader = make_kubernetes_lease("router-b:1")

    first = reader.read()
    clock.advance(2.0)
    wall.advance(2.0)
    second = reader.read()

    assert (first.epoch, first.holder, first.expires_at) == (1, "router-a:1", wall.now - 2 + TTL)
    assert second.expires_at == first.expires_at


def test_read_returns_none_for_an_absent_lease(make_kubernetes_lease):
    assert make_kubernetes_lease().read() is None


@pytest.mark.parametrize(
    "spec",
    [{"leaseTransitions": -1}, {"leaseDurationSeconds": "5"}, {"holderIdentity": 7}],
    ids=["negative-epoch", "text-duration", "numeric-holder"],
)
def test_read_refuses_a_lease_with_an_invalid_field(make_kubernetes_lease, leases, spec):
    make_kubernetes_lease().claim()
    leases.touch(**spec)

    with pytest.raises(LeaseError, match=NAME):
        make_kubernetes_lease("router-b:1").read()


def test_read_reports_an_unreachable_api_server_as_lease_error(make_kubernetes_lease, leases):
    leases.errors.append(k.Unavailable(0, "Unavailable", "connection refused"))

    with pytest.raises(LeaseError, match="connection refused"):
        make_kubernetes_lease().read()


@pytest.mark.parametrize(
    ("landed", "renewed"),
    [(True, True), (False, True)],
    ids=["write-landed", "write-lost"],
)
def test_renew_reads_the_lease_again_after_a_reply_it_lost(
    make_kubernetes_lease, leases, clock, landed, renewed
):
    lease = make_kubernetes_lease()
    lease.claim()
    lost = k.OutcomeUnknown(0, "OutcomeUnknown", "reply lost")
    (leases.landed if landed else leases.errors).append(lost)

    assert lease.renew() is renewed
    assert lease.owned


def test_release_retries_once_through_a_conflict_while_the_lease_is_this_holder(
    make_kubernetes_lease, leases
):
    lease = make_kubernetes_lease()
    lease.claim()
    leases.touch()

    lease.release()

    assert leases.objects[NAME]["spec"]["holderIdentity"] == ""
    assert not lease.owned


def test_release_leaves_a_lease_another_router_took(make_kubernetes_lease, leases):
    lease = make_kubernetes_lease()
    lease.claim()
    leases.touch(holderIdentity="router-b:1")

    lease.release()

    assert leases.objects[NAME]["spec"]["holderIdentity"] == "router-b:1"
