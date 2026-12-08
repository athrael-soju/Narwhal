"""Tests for run directory pruning, private files, router storage changes and pass outcomes."""

from __future__ import annotations

import json
import logging
import os
from decimal import Decimal

import pytest

from narwhal.deployment.kubernetes.controller import passes, runs
from narwhal.deployment.kubernetes.controller.router_storage import (
    quantity,
    router_storage_change,
)

OLD = [f"00000000-0000-4000-8000-00000000000{n}" for n in range(4)]


def make_run(state, uid, mtime, record=None):
    """Create the run directory of a fleet with a modification time and an optional record."""
    directory = runs.run_directory(state, "ns", uid)
    directory.mkdir(parents=True)
    if record is not None:
        run_id = uid[-1] * 32
        (directory / "run.json").write_text(json.dumps({**record, "run_id": run_id}))
    os.utime(directory, (mtime, mtime))
    return directory


def test_prune_runs_keeps_the_newest_and_deletes_the_rest(state, accessed):
    record = json.loads((accessed.directory / "run.json").read_text())
    for n, uid in enumerate(OLD):
        make_run(state, uid, 1000 + n, record)

    pruned: list[str] = []
    kept = runs.prune_runs(
        state, "ns", keep="current", retain=3, prune_tree=lambda run: not pruned.append(run)
    )

    assert kept == [OLD[3], OLD[2]]
    assert sorted(p.name for p in (state / "runs" / "ns").iterdir()) == [OLD[2], OLD[3]]
    assert sorted(pruned) == ["0" * 32, "1" * 32]


def test_prune_runs_keeps_a_run_whose_work_tree_is_not_pruned_yet(state, accessed):
    record = json.loads((accessed.directory / "run.json").read_text())
    for n, uid in enumerate(OLD):
        make_run(state, uid, 1000 + n, record)

    runs.prune_runs(state, "ns", keep="current", retain=3, prune_tree=lambda run: run != "0" * 32)

    assert sorted(p.name for p in (state / "runs" / "ns").iterdir()) == [OLD[0], OLD[2], OLD[3]]


def test_prune_runs_keeps_the_current_run_and_the_reuse_source(state):
    for n, uid in enumerate(OLD):
        make_run(state, uid, 1000 + n)

    kept = runs.prune_runs(state, "ns", keep=OLD[3], retain=1, source=OLD[0])

    assert kept == []
    assert sorted(p.name for p in (state / "runs" / "ns").iterdir()) == [OLD[0], OLD[3]]


def test_prune_runs_leaves_entries_that_are_no_fleet_run(state):
    parent = state / "runs" / "ns"
    (parent / "notes").mkdir(parents=True)
    (parent / OLD[1]).write_text("file")
    (parent / OLD[2]).symlink_to(parent / "notes")

    assert runs.prune_runs(state, "ns", keep="", retain=1) == []
    assert sorted(p.name for p in parent.iterdir()) == [OLD[1], OLD[2], "notes"]


def test_write_private_writes_a_file_read_private_returns(tmp_path):
    directory = tmp_path / "run"
    runs.private_dirs(directory)

    runs.write_private(directory, "stall.json", {"generation": 2})

    assert runs.read_private(directory / "stall.json") == {"generation": 2}
    assert oct(directory.stat().st_mode & 0o777) == "0o700"


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(None, id="missing"),
        pytest.param("{", id="malformed"),
        pytest.param("[1]", id="list"),
        pytest.param("link", id="symbolic-link"),
    ],
)
def test_read_private_returns_none_for_an_unusable_file(tmp_path, content):
    path = tmp_path / "found.json"
    if content == "link":
        (tmp_path / "target.json").write_text(json.dumps({"a": 1}))
        path.symlink_to(tmp_path / "target.json")
    elif content is not None:
        path.write_text(content)

    assert runs.read_private(path) is None


def test_read_record_returns_none_for_a_malformed_record(tmp_path):
    (tmp_path / "run.json").write_text("{")

    assert runs.read_record(tmp_path) is None
    assert runs.read_record(tmp_path / "none") is None


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("1Gi", Decimal(2**30)),
        ("1500M", Decimal(1_500_000_000)),
        ("0.5Ki", Decimal(512)),
        ("2k", Decimal(2000)),
        (" 7 ", Decimal(7)),
        ("1K", None),
        ("1ki", None),
        ("1Xi", None),
        ("-1Gi", None),
        (5, None),
    ],
)
def test_quantity_reads_a_kubernetes_quantity(text, value):
    assert quantity(text) == value


def claim_template(storage_class="fast", size="1Gi"):
    """Router StatefulSet with one volume claim template."""
    template = {
        "metadata": {"name": "router-state"},
        "spec": {"storageClassName": storage_class, "resources": {"requests": {"storage": size}}},
    }
    return {"spec": {"volumeClaimTemplates": [template]}}


@pytest.mark.parametrize(
    ("live", "routers"),
    [
        pytest.param({"spec": {}}, {}, id="empty-dir-kept"),
        pytest.param(claim_template(), {"storageClassName": "fast", "size": "1Gi"}, id="same"),
        pytest.param(claim_template(), {"storageClassName": "fast", "size": "1024Mi"}, id="units"),
    ],
)
def test_router_storage_change_accepts_the_volumes_the_statefulset_holds(live, routers):
    assert router_storage_change(live, routers) is None


@pytest.mark.parametrize(
    ("live", "routers", "named"),
    [
        pytest.param({"spec": {}}, {"storageClassName": "fast"}, "emptyDir", id="to-claims"),
        pytest.param(claim_template(), {}, "storageClassName is unset", id="to-empty-dir"),
        pytest.param(
            claim_template(), {"storageClassName": "slow", "size": "1Gi"}, "use fast", id="class"
        ),
        pytest.param(
            claim_template(), {"storageClassName": "fast", "size": "2Gi"}, "size is 2Gi", id="size"
        ),
    ],
)
def test_router_storage_change_refuses_a_change_of_the_claim_template(live, routers, named):
    why = router_storage_change(live, routers)

    assert named in why
    assert "StatefulSet router" in why


def test_message_cuts_text_to_the_status_limit():
    assert passes.message("x" * 40000) == "x" * (passes.MESSAGE_MAX - 3) + "..."
    assert passes.message("short") == "short"


@pytest.mark.parametrize(
    ("outcome", "level", "text"),
    [
        pytest.param(
            passes.Outcome(stalled=("R", "why")), logging.WARNING, "stalled: why", id="stalled"
        ),
        pytest.param(
            passes.Outcome(stopped=True), logging.INFO, "the fleet is stopped", id="stopped"
        ),
        pytest.param(passes.Outcome(stopping=True), logging.INFO, "the fleet stops", id="stopping"),
        pytest.param(
            passes.Outcome(retrying="lost"), logging.WARNING, "retrying: lost", id="retry"
        ),
        pytest.param(passes.Outcome(), logging.INFO, "passed", id="passed"),
    ],
)
def test_outcome_line_gives_the_level_and_text_of_each_outcome(outcome, level, text):
    assert passes.outcome_line(outcome) == (level, text)
