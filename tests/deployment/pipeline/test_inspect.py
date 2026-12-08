"""Tests for the inspection of a run record and its live facts."""

from __future__ import annotations

import threading
import time

import pytest

from narwhal.deployment.pipeline import run_record
from narwhal.deployment.pipeline.commands import current_interruption
from narwhal.deployment.pipeline.runner.contract import (
    Refreshed,
    StageFailed,
    StaticTopology,
    Unobserved,
)
from narwhal.deployment.pipeline.runner.run import at_once

RECORDED = {"host": "h1", "generation": 1}
LATER = {"host": "h1", "generation": 2}


class Watcher:
    """Fake watcher that keeps the planned and checked keys."""

    def __init__(self):
        self.planned_keys = []
        self.checked_keys = []

    def planned(self, keys):
        """Keep the keys of the planned checks."""
        self.planned_keys.extend(keys)

    def checked(self, name):
        """Keep the key of a finished check."""
        self.checked_keys.append(name)


@pytest.fixture
def started(make_runner, inputs):
    """Runner whose run passed every stage."""
    runner = make_runner()
    runner.run(inputs)
    return runner


def states(checks):
    """State of each live check by its key."""
    return {check.key: check.state for check in checks}


def test_inspect_refuses_a_directory_without_a_run_record(make_runner):
    with pytest.raises(ValueError, match="holds no run record"):
        make_runner().inspect(refresh=False)


@pytest.mark.parametrize(
    ("current", "state"),
    [
        pytest.param(RECORDED, "holds", id="holds"),
        pytest.param(None, "gone", id="gone"),
        pytest.param(LATER, "changed", id="changed"),
        pytest.param(Unobserved(RECORDED), "not observed", id="unobserved"),
        pytest.param(Refreshed(LATER), "restarted and checked", id="checked"),
        pytest.param(Refreshed(LATER, checked=False), "restarted, not checked", id="unchecked"),
        pytest.param(OSError("unreachable"), "unreadable", id="unreadable"),
    ],
)
def test_inspect_reports_the_state_of_each_live_fact(started, fleet, current, state):
    fleet.processes["h1"] = current

    _, checks = started.inspect(refresh=False)

    assert states(checks) == {"process[h1]": state, "process[h2]": "holds"}


def test_inspect_reports_a_live_fact_that_an_older_record_lacks_as_not_recorded(started, run_dir):
    record = run_record.read(run_dir)
    del record["stages"]["start[h1]"]["products"]["process"]
    record["stages"]["start[h1]"]["observed_at"].pop("process", None)
    run_record.write(run_dir, record)

    _, checks = started.inspect(refresh=False)

    assert states(checks) == {"process[h1]": "not recorded", "process[h2]": "holds"}


def test_inspect_skips_a_live_fact_that_an_older_record_lacks_on_a_dropped_instance(
    make_runner, started, run_dir
):
    record = run_record.read(run_dir)
    del record["stages"]["start[h2]"]["products"]["process"]
    record["stages"]["start[h2]"]["observed_at"].pop("process", None)
    run_record.write(run_dir, record)
    smaller = make_runner(topology=StaticTopology({"H": ("h1",)}))

    _, checks = smaller.inspect(refresh=False)

    assert states(checks) == {"process[h1]": "holds"}


def test_inspect_leaves_out_the_failed_stage_of_a_dropped_instance(make_runner, inputs, fleet):
    fleet.failures["check[h2]"] = RuntimeError("boom")
    with pytest.raises(StageFailed):
        make_runner().run(inputs)
    smaller = make_runner(topology=StaticTopology({"H": ("h1",)}))
    smaller.run(inputs, until="start")

    record, _ = smaller.inspect(refresh=False)

    assert "start[h2]" in record["stages"]
    assert "check[h2]" not in record["stages"]


def test_inspect_keeps_a_failed_stage_while_the_instances_are_unknown(make_runner, inputs, fleet):
    fleet.failures["check[h2]"] = RuntimeError("boom")
    with pytest.raises(StageFailed):
        make_runner().run(inputs)

    record, _ = make_runner(topology=StaticTopology({"H": ()})).inspect(refresh=False)

    assert record["stages"]["check[h2]"]["status"] == "failed"


def test_inspect_returns_the_record_with_stages_in_graph_order(started):
    record, _ = started.inspect(refresh=False)

    assert list(record["stages"])[:3] == ["fetch", "start[h1]", "start[h2]"]


@pytest.mark.parametrize(("refresh", "recorded"), [(True, LATER), (False, RECORDED)])
def test_inspect_records_a_checked_restart_only_with_refresh(
    started, fleet, run_dir, refresh, recorded
):
    fleet.processes["h1"] = Refreshed(LATER)

    started.inspect(refresh=refresh)

    assert run_record.read(run_dir)["stages"]["start[h1]"]["products"]["process"] == recorded


def test_inspect_skips_a_missing_instance_the_fleet_dropped(make_runner, started, fleet):
    fleet.processes["h2"] = OSError("host removed")
    smaller = make_runner(topology=StaticTopology({"H": ("h1",)}))

    _, checks = smaller.inspect(refresh=False)

    assert states(checks) == {"process[h1]": "holds"}


def test_inspect_tells_a_watcher_about_each_check(started):
    watcher = Watcher()

    started.inspect(refresh=False, watcher=watcher)

    assert watcher.planned_keys == ["process[h1]", "process[h2]"]
    assert sorted(watcher.checked_keys) == ["process[h1]", "process[h2]"]


def test_an_interrupted_inspection_ends_the_running_checks_and_skips_the_queued_ones():
    running, idle, ended = threading.Event(), threading.Event(), []

    def interrupted():
        assert running.wait(2)
        raise KeyboardInterrupt

    def check():
        interruption = current_interruption()
        if interruption is not None:
            interruption._enter("ssh")
        running.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if interruption is not None and interruption._interrupted("ssh"):
                ended.append("interrupted")
                return
            idle.wait(0.001)
        ended.append("time limit")

    with pytest.raises(KeyboardInterrupt):
        at_once([interrupted, check, check, check], 2)

    assert set(ended) == {"interrupted"}
    assert len(ended) < 3


def test_inspect_checks_concurrent_instances_at_once(make_runner, started, fleet):
    fleet.processes["h2"] = None

    _, checks = make_runner(concurrency=2).inspect(refresh=False)

    assert states(checks) == {"process[h1]": "holds", "process[h2]": "gone"}
