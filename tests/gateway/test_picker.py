"""Tests for the choice of the ready router that holds the Lease."""

from __future__ import annotations

import pytest

from narwhal.gateway import picker as p
from narwhal.gateway.picker import Pick, Picker


@pytest.mark.parametrize(
    ("pods", "port", "margin", "named"),
    [
        ([], 8000, 1.0, "router pods"),
        (["r", "r"], 8000, 1.0, "router pods"),
        (["r"], 0, 1.0, "port 0"),
        (["r"], 65536, 1.0, "port 65536"),
        (["r"], 8000, float("nan"), "safety margin"),
    ],
    ids=["no-pods", "duplicate-pods", "port-0", "port-too-high", "nan-margin"],
)
def test_picker_rejects_an_invalid_setting(pods, port, margin, named):
    with pytest.raises(ValueError, match=named):
        Picker(pods, port, safety_margin_s=margin)


@pytest.mark.parametrize(
    ("ip", "endpoint"), [("10.0.0.1", "10.0.0.1:8000"), ("fd00::1", "[fd00::1]:8000")]
)
def test_pick_returns_the_ready_lease_holders_endpoint(picker, pod, ip, endpoint):
    picker.observe_pod("router-0", pod(ip))

    assert picker.pick() == Pick("router-0", endpoint)


@pytest.mark.parametrize(("elapsed", "reason"), [(3.49, ""), (3.5, p.STALE)])
def test_a_renewal_older_than_the_duration_less_margin_and_delay_is_stale(
    picker, clock, elapsed, reason
):
    clock[0] += elapsed

    assert picker.pick().reason == reason


@pytest.mark.parametrize(
    ("spec", "written", "container", "subset", "reason"),
    [
        (None, True, "containerd://a", None, p.NO_LEASE),
        ({"holderIdentity": ""}, True, "containerd://a", None, p.RELEASED),
        ({}, False, "containerd://a", None, p.UNCONFIRMED),
        ({"leaseDurationSeconds": -1}, True, "containerd://a", None, p.STALE),
        ({"holderIdentity": "router-9:b"}, True, "containerd://a", None, p.UNKNOWN_HOLDER),
        ({}, True, "containerd://b", None, p.RESTARTED),
        ({}, True, "containerd://a", ["10.0.0.2:8000"], p.OUTSIDE_SUBSET),
    ],
    ids=["no-lease", "released", "unconfirmed", "stale", "unknown-holder", "restarted", "subset"],
)
def test_pick_refuses_with_the_reason_no_router_may_take_the_request(
    picker, lease, pod, spec, written, container, subset, reason
):
    picker.observe_lease(None if spec is None else lease(version="2", **spec), written=written)
    picker.observe_pod("router-0", pod(container=container))

    assert picker.pick(subset).reason == reason


@pytest.mark.parametrize(
    "change",
    [
        lambda pod: pod["status"]["conditions"][0].update(status="False"),
        lambda pod: pod["status"].update(phase="Pending"),
        lambda pod: pod["status"].update(podIP=""),
        lambda pod: pod["status"]["containerStatuses"][0].update(state={"waiting": {}}),
        lambda pod: pod["metadata"].update(deletionTimestamp="2026-01-01T00:00:00Z"),
    ],
    ids=["not-ready", "pending", "no-ip", "container-not-running", "deleting"],
)
def test_a_holder_whose_pod_cannot_serve_is_not_ready(picker, pod, change):
    found = pod()
    change(found)

    picker.observe_pod("router-0", found)

    assert picker.pick() == Pick("router-0", reason=p.NOT_READY)


def test_a_holder_restarted_in_its_term_is_picked_again_in_its_next_term(picker, lease, pod):
    picker.observe_pod("router-0", pod(container="containerd://b"))
    picker.observe_lease(lease(version="2", epoch=2), written=True)

    assert picker.pick() == Pick("router-0", "10.0.0.1:8000")


def test_rereading_the_lease_version_already_seen_keeps_its_renewal(picker, lease):
    picker.observe_lease(lease(), written=False)

    assert picker.pick() == Pick("router-0", "10.0.0.1:8000")


def test_lease_changes_count_holder_and_epoch_changes_and_deletion(picker, lease):
    picker.observe_lease(lease(version="2"), written=True)
    picker.observe_lease(lease("router-1:boot-1", version="3"), written=True)
    picker.observe_lease(lease("router-1:boot-1", version="4", epoch=2), written=True)
    picker.observe_lease(None, written=True)

    assert picker.counts()[2] == 3
