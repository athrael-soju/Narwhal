"""Tests for the decode seat limit the router's monitor projects with."""

from __future__ import annotations

from typing import Any

from narwhal.serving.seats import decode_seats


def test_the_monitor_falls_back_to_the_profiled_decode_seats_without_an_attested_limit(
    router: Any,
) -> None:
    iids = sorted(router.monitor.instances)
    assert iids
    assert not router.sequence_limits
    for iid in iids:
        # The full-engine check in _seated_decode_engines reads decode_seats; the seat
        # projection in InstanceMonitor.seat_legs reads monitor.sequence_limit. They agree.
        assert router.monitor.sequence_limit(iid) == decode_seats(router, iid) > 0


def test_an_attested_sequence_limit_wins_over_the_profile(router: Any) -> None:
    iid = sorted(router.monitor.instances)[0]
    router.sequence_limits[iid] = 3

    assert router.monitor.sequence_limit(iid) == 3
