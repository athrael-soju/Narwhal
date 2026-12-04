"""Tests for the file lease and the lease options."""

from __future__ import annotations

import fcntl
import json
import math
import os

import pytest

from narwhal.runtime.lease import (
    ARGUMENT_NAMES,
    FLAG_NAMES,
    FileLease,
    LeaseError,
    LeaseOptions,
    holder_router,
    new_holder,
)
from narwhal.runtime.witness_lease import WitnessLease

TTL = 5.0
MARGIN = 1.0


@pytest.fixture
def make_file_lease(lease_path, clock, wall):
    """Make a file lease on the fake clocks, with a 5 s TTL and a 1 s margin."""

    def make(holder: str = "router-a:1", **options) -> FileLease:
        return FileLease(
            options.pop("path", lease_path),
            holder,
            TTL,
            safety_margin_s=options.pop("safety_margin_s", MARGIN),
            wall_clock=wall,
            monotonic_clock=clock,
            sleep=clock.advance,
            **options,
        )

    return make


def stored(path) -> dict:
    """Lease document stored at a path."""
    return json.loads(path.read_text())


@pytest.mark.parametrize(
    ("holder", "ttl", "margin", "match"),
    [
        pytest.param("", TTL, 0.0, "holder", id="empty-holder"),
        pytest.param("a", math.inf, 0.0, "ttl", id="infinite-ttl"),
        pytest.param("a", 0.0, 0.0, "ttl", id="zero-ttl"),
        pytest.param("a", TTL, math.nan, "margin", id="nan-margin"),
        pytest.param("a", TTL, -0.1, "margin", id="negative-margin"),
        pytest.param("a", TTL, TTL, "margin", id="margin-equal-to-ttl"),
    ],
)
def test_file_lease_rejects_settings_it_cannot_fence_on(lease_path, holder, ttl, margin, match):
    with pytest.raises(ValueError, match=match):
        FileLease(lease_path, holder, ttl, safety_margin_s=margin)


def test_claim_of_an_absent_lease_writes_epoch_one_for_the_holder(
    make_file_lease, lease_path, wall
):
    lease = make_file_lease()

    assert lease.claim()

    assert (lease.epoch, lease.owned, lease.valid()) == (1, True, True)
    assert stored(lease_path) == {
        "schema": "narwhal.router-lease",
        "schema_version": 1,
        "epoch": 1,
        "holder": "router-a:1",
        "expires_at": wall.now + TTL,
        "updated_at": wall.now,
    }


def test_claim_is_refused_while_another_holder_lease_lasts(make_file_lease, wall):
    make_file_lease("router-a:1").claim()
    wall.advance(TTL - 0.1)
    other = make_file_lease("router-b:1")

    assert not other.claim()
    assert not other.owned


def test_claim_of_an_expired_lease_advances_the_epoch(make_file_lease, lease_path, wall):
    make_file_lease("router-a:1").claim()
    wall.advance(TTL)
    other = make_file_lease("router-b:1")

    assert other.claim()
    assert other.epoch == 2
    assert stored(lease_path)["holder"] == "router-b:1"


def test_claim_by_the_unexpired_holder_keeps_its_epoch(make_file_lease, wall):
    lease = make_file_lease()
    lease.claim()
    wall.advance(1.0)

    assert lease.claim()
    assert lease.epoch == 1


def test_lease_is_valid_until_the_ttl_less_the_safety_margin(make_file_lease, clock):
    lease = make_file_lease()
    lease.claim()

    clock.advance(TTL - MARGIN - 0.01)
    assert lease.valid()
    clock.advance(0.01)
    assert not lease.valid()
    assert lease.owned


def test_renew_extends_the_expiry_and_the_local_deadline(make_file_lease, lease_path, clock, wall):
    lease = make_file_lease()
    lease.claim()
    clock.advance(3.0)
    wall.advance(3.0)

    assert lease.renew()

    clock.advance(TTL - MARGIN - 0.01)
    assert lease.valid()
    assert stored(lease_path)["expires_at"] == wall.now + TTL


def test_renew_fences_a_holder_whose_epoch_another_router_claimed(make_file_lease, wall):
    lease = make_file_lease("router-a:1")
    lease.claim()
    wall.advance(TTL)
    make_file_lease("router-b:1").claim()

    assert not lease.renew()
    assert not lease.owned
    assert not lease.renew()


def test_renew_fences_when_the_lock_stays_held_past_the_holder_deadline(make_file_lease, clock):
    lease = make_file_lease()
    lease.claim()
    with lease.lock_path.open("a+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)

        assert not lease.renew()

    assert clock.now >= 1000.0 + TTL - MARGIN


def test_renew_keeps_the_lease_until_its_local_deadline_while_the_directory_is_away(
    make_file_lease, tmp_path, clock, wall
):
    shared = tmp_path / "shared"
    shared.mkdir()
    lease = make_file_lease(path=shared / "router.lease")
    lease.claim()
    shared.rename(tmp_path / "away")

    assert lease.renew()
    assert lease.owned

    clock.advance(TTL - MARGIN)
    assert not lease.renew()

    (tmp_path / "away").rename(shared)
    wall.advance(TTL - MARGIN)
    assert lease.renew()
    assert lease.valid()


def test_claim_reports_a_lock_held_for_a_whole_lease_period(make_file_lease):
    lease = make_file_lease()
    with lease.lock_path.open("a+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)

        with pytest.raises(LeaseError, match="lock"):
            lease.claim()

    assert not lease.owned


def test_release_frees_the_lease_for_the_next_claim_at_once(make_file_lease, lease_path, wall):
    lease = make_file_lease("router-a:1")
    lease.claim()

    lease.release()

    assert not lease.owned
    assert stored(lease_path)["expires_at"] == wall.now
    other = make_file_lease("router-b:1")
    assert other.claim()
    assert other.epoch == 2


def test_release_leaves_a_replacement_holder_lease_alone(make_file_lease, lease_path, wall):
    lease = make_file_lease("router-a:1")
    lease.claim()
    wall.advance(TTL)
    make_file_lease("router-b:1").claim()
    before = stored(lease_path)

    lease.release()

    assert stored(lease_path) == before


def test_read_returns_none_without_a_lease_file(make_file_lease):
    assert make_file_lease().read() is None


def test_read_returns_the_stored_record(make_file_lease, wall):
    make_file_lease().claim()

    record = make_file_lease("router-b:1").read()

    assert (record.epoch, record.holder, record.expires_at) == (1, "router-a:1", wall.now + TTL)


LEASE_DOCUMENT = {
    "schema": "narwhal.router-lease",
    "schema_version": 1,
    "epoch": 3,
    "holder": "router-a:1",
    "expires_at": 1.0,
    "updated_at": 1.0,
}


@pytest.mark.parametrize(
    ("change", "match"),
    [
        pytest.param({"extra": 1}, "unknown fields", id="unknown-field"),
        pytest.param({"holder": None}, "missing fields", id="missing-field"),
        pytest.param({"epoch": 0}, "epoch", id="zero-epoch"),
        pytest.param({"epoch": True}, "epoch", id="boolean-epoch"),
        pytest.param({"holder": ""}, "holder", id="empty-holder"),
        pytest.param({"expires_at": "soon"}, "expires_at", id="text-expiry"),
        pytest.param({"updated_at": math.inf}, "updated_at", id="infinite-update"),
    ],
)
def test_read_rejects_a_malformed_lease_document(make_file_lease, lease_path, change, match):
    document = {**LEASE_DOCUMENT, **change}
    document = {name: value for name, value in document.items() if value is not None}
    lease_path.write_text(json.dumps(document))

    with pytest.raises(LeaseError, match=match):
        make_file_lease().read()


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("{not json", id="torn"),
        pytest.param(json.dumps({**LEASE_DOCUMENT, "schema": "other"}), id="other-schema"),
    ],
)
def test_claim_on_an_unreadable_lease_raises_and_leaves_the_router_unowned(
    make_file_lease, lease_path, content
):
    lease_path.write_text(content)
    lease = make_file_lease()

    with pytest.raises(LeaseError, match=r"router\.lease"):
        lease.claim()

    assert not lease.owned


def test_a_missing_lease_directory_is_refused_not_created(make_file_lease, tmp_path):
    lease = make_file_lease(path=tmp_path / "mount" / "router.lease")

    with pytest.raises(LeaseError, match="does not exist"):
        lease.claim()

    assert not (tmp_path / "mount").exists()


def test_a_missing_witness_file_refuses_every_lease_operation(make_file_lease, tmp_path):
    lease = make_file_lease(witness=tmp_path / "mounted")

    with pytest.raises(LeaseError, match="witness"):
        lease.read()

    (tmp_path / "mounted").touch()
    assert lease.claim()


def test_remove_orphans_removes_only_stale_temporary_files_of_this_lease(make_file_lease, tmp_path):
    lease = make_file_lease()
    hexdigits = "0" * 32
    stale = tmp_path / f".router.lease.123.{hexdigits}.tmp"
    fresh = tmp_path / f".router.lease.124.{hexdigits}.now"
    foreign = tmp_path / f".other.lease.123.{hexdigits}.tmp"
    for path in (stale, fresh, foreign):
        path.touch()
    os.utime(stale, (0, 0))
    os.utime(foreign, (0, 0))

    removed = lease.remove_orphans()

    assert removed == [stale]
    assert not stale.exists()
    assert fresh.exists()
    assert foreign.exists()


def test_new_holder_names_the_router_it_starts():
    holder = new_holder("router-a")

    assert holder != new_holder("router-a")
    assert holder_router(holder) == "router-a"
    assert holder_router("plain") == "plain"


def test_options_share_a_lease_only_when_they_name_one():
    assert not LeaseOptions().shared
    assert not LeaseOptions(witness="/w").shared
    assert LeaseOptions(path="/l").shared
    assert LeaseOptions(url="http://w:8470").shared
    assert LeaseOptions(kubernetes="narwhal-router").shared


@pytest.mark.parametrize(
    ("options", "field"),
    [
        pytest.param({"ttl_s": math.inf}, "ttl_s", id="infinite-ttl"),
        pytest.param({"renew_interval_s": math.nan}, "renew_interval_s", id="nan-interval"),
        pytest.param({"path": "/l", "url": "http://w:1"}, "path", id="two-stores"),
        pytest.param({"witness": "/w"}, "witness", id="witness-without-path"),
        pytest.param({"safety_margin_s": -1.0}, "safety_margin_s", id="negative-margin"),
        pytest.param({"renew_interval_s": 0.0}, "ttl_s", id="zero-interval"),
        pytest.param({"ttl_s": 2.0}, "ttl_s", id="ttl-within-interval-and-margin"),
        pytest.param({"kubernetes": "Bad_Name"}, "kubernetes", id="kubernetes-name"),
        pytest.param({"kubernetes": "lease", "ttl_s": 5.5}, "kubernetes", id="kubernetes-ttl"),
        pytest.param({"url": "https://w:1"}, "url", id="witness-scheme"),
        pytest.param({"url": "http://w:1", "safety_margin_s": 0.0}, "url", id="witness-margin"),
    ],
)
@pytest.mark.parametrize("names", [FLAG_NAMES, ARGUMENT_NAMES], ids=["flags", "arguments"])
def test_options_check_names_the_offending_option(options, field, names):
    with pytest.raises(ValueError, match=names[field]):
        LeaseOptions(**options).check(names)


def test_options_check_accepts_the_defaults_and_each_store():
    LeaseOptions().check()
    LeaseOptions(path="/l", witness="/w").check()
    LeaseOptions(kubernetes="narwhal-router").check()
    LeaseOptions(url="http://witness:8470").check()


def test_options_without_a_store_build_no_lease(token):
    assert LeaseOptions().build("router-a:1", token) is None


def test_options_build_a_file_lease_and_remove_its_orphans(tmp_path, token):
    orphan = tmp_path / f".router.lease.9.{'f' * 32}.tmp"
    orphan.touch()
    os.utime(orphan, (0, 0))

    lease = LeaseOptions(path=str(tmp_path / "router.lease")).build("router-a:1", token)

    assert isinstance(lease, FileLease)
    assert (lease.holder, lease.ttl_s, lease.safety_margin_s) == ("router-a:1", 5.0, 1.0)
    assert not orphan.exists()


def test_options_build_a_file_lease_even_when_its_directory_is_missing(tmp_path, token):
    lease = LeaseOptions(path=str(tmp_path / "gone" / "router.lease")).build("a:1", token)

    assert isinstance(lease, FileLease)


@pytest.fixture
def url_lease(token):
    """Witness lease built from the lease options."""
    lease = LeaseOptions(url="http://witness:8470/").build("router-a:1", token)
    yield lease
    lease.close()


def test_options_build_a_witness_lease_for_a_url(url_lease):
    assert isinstance(url_lease, WitnessLease)
    assert url_lease.url == "http://witness:8470"
