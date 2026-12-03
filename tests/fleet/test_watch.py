"""These tests check that `Reader` reads the state and metrics of the lease holder."""

from __future__ import annotations

import pytest

from narwhal.fleet.routers import NoController
from narwhal.fleet.watch import Reader

from .conftest import STANDBY


def test_fetch_reads_state_and_metrics_from_the_router_that_took_over(fleet):
    fleet.holder = STANDBY

    with Reader(fleet.client()) as reader:
        state, metrics = reader.fetch("ignored")

    assert state == fleet.state
    assert metrics == ""
    assert reader.url == STANDBY


@pytest.mark.parametrize(
    ("outage", "error"),
    [
        (lambda f: setattr(f, "holder", None), NoController),
        (lambda f: setattr(f, "state", []), ValueError),
    ],
    ids=["no-holder", "state-not-an-object"],
)
def test_fetch_raises_when_no_router_gives_the_fleet_state(fleet, outage, error):
    outage(fleet)

    with Reader(fleet.client(), read_s=0.02) as reader, pytest.raises(error):
        reader.fetch("ignored")


def test_a_failed_fetch_runs_the_check_of_the_way_to_the_routers(fleet):
    fleet.down.update(fleet.urls)

    def check():
        raise ConnectionAbortedError

    with Reader(fleet.client(), check=check) as reader, pytest.raises(ConnectionAbortedError):
        reader.fetch("ignored")
