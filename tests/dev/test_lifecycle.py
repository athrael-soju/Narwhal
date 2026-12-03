"""Tests for the lifecycle of a workstation fleet: status, lock, teardown and router token."""

from __future__ import annotations

import json
import stat

import pytest

from narwhal.dev import graph, launch, lifecycle

from .conftest import DEAD, write_json


def test_read_refuses_a_document_that_is_no_json_object(tmp_path):
    with pytest.raises(ValueError, match="expected a JSON object"):
        lifecycle.read(write_json(tmp_path / "list.json", []))


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"schema_version": 2}, "schema version 1"),
        ({"python_executable": "/usr/bin/true"}, "Python environment"),
        (
            {"start": "launched", "ports": {"router": 1, "engine_first": 2}},
            "ports.attestation_first",
        ),
    ],
    ids=["schema", "other-python", "launched-without-ports"],
)
def test_instance_refuses_a_record_it_cannot_run(launched, change, named):
    root = launched()
    instance = json.loads((root / "instance.json").read_text())
    write_json(root / "instance.json", {**instance, **change})

    with pytest.raises(ValueError, match=named):
        lifecycle.instance(root)


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"run": 1}, "run must be str"),
        ({"processes": {}}, "processes must be list"),
        ({"verification": 1}, "verification"),
        ({"processes": [{"name": "router"}]}, r"processes\[0\]"),
        ({"processes": [{"name": "r", "identity": {**DEAD, "pid": 0}}]}, "identity.pid"),
        ({"processes": [{"name": "r", "identity": {**DEAD, "boot_id": " "}}]}, "boot_id"),
        ({"processes": [{"name": "r", "identity": {**DEAD, "start_ticks": -1}}]}, "start_ticks"),
        ({"failure": {"stage": "verify"}}, "failure"),
    ],
    ids=["run", "processes", "verification", "no-identity", "pid", "boot", "ticks", "failure"],
)
def test_status_refuses_a_lifecycle_record_naming_the_field(launched, change, named):
    root = launched()
    state = json.loads((root / "lifecycle.json").read_text())
    write_json(root / "lifecycle.json", {**state, **change})

    with pytest.raises(lifecycle.LifecycleDocumentError, match=named):
        lifecycle.status(root)


def test_a_second_lifecycle_command_is_refused_while_the_first_holds_the_lock(tmp_path):
    with lifecycle.locked(tmp_path), pytest.raises(ValueError, match="another lifecycle command"):
        lifecycle.locked(tmp_path).__enter__()


def test_status_of_a_fleet_without_a_lifecycle_record_is_stopped(launched):
    assert lifecycle.status(launched(phase=None)) == {"status": "stopped"}


def test_status_reports_starting_while_run_holds_the_lock(launched):
    root = launched(phase="starting")

    with lifecycle.locked(root):
        assert lifecycle.status(root)["status"] == "starting"


def test_status_of_a_failed_run_whose_processes_all_ended_is_stopped(launched):
    root = launched(phase="failed", processes=[{"name": "router", "identity": DEAD}])

    assert lifecycle.status(root)["status"] == "stopped"


def test_status_names_each_failed_condition_of_a_fleet_that_is_up(launched):
    root = launched(phase="ready", processes=[{"name": "router", "identity": DEAD}])
    state = json.loads((root / "lifecycle.json").read_text())
    write_json(root / "lifecycle.json", {**state, "failure": {"message": "verify failed"}})
    engine = root / "run-1" / "launch" / "stages" / "engine-prepare" / "engine-1" / "attempt-1"
    write_json(engine / "engine-1" / "native-process.json", DEAD)

    found = lifecycle.status(root)

    assert found["status"] == "degraded"
    assert found["processes"] == []
    problems = "\n".join(found["problems"])
    for named in ("engine-1 process identity expired", "verify failed", "router health"):
        assert named in problems


def test_status_of_an_up_fleet_without_the_runs_fleet_file_is_degraded(launched):
    root = launched(
        phase="launched", processes=[{"name": "router", "identity": DEAD}], router_fleet=False
    )

    found = lifecycle.status(root)

    assert found["status"] == "degraded"
    assert "owned process count differs" in found["problems"][-1]


def test_down_records_the_fleet_stopped_and_recovers_interrupted_helpers(launched):
    root = launched(processes=[{"name": "router", "identity": DEAD}])
    run = root / "run-1"
    write_json(run / "engine-1" / "native-process.json", DEAD)
    helper = {"stage": "profile-1p1d", "status": "running", "processes": {}, **DEAD}
    write_json(run / "profile-1p1d.stage.json", helper)

    assert lifecycle.down(root) == {"status": "stopped", "run": str(run)}
    teardown = json.loads((run / "teardown.json").read_text())
    assert (teardown["stopped"], teardown["errors"]) == (["helper:profile-1p1d"], [])
    assert json.loads((run / "profile-1p1d.stage.json").read_text())["status"] == "recovered"


def test_remove_deletes_the_run_directory(launched):
    root = launched()

    assert lifecycle.remove(root)["status"] == "removed"
    assert not root.exists()


def test_launches_lists_each_engines_attempts_oldest_first(tmp_path):
    stages = tmp_path / launch.RECORD / "stages" / "engine-prepare"
    for engine, attempt in (("engine-2", 1), ("engine-1", 10), ("engine-1", 2)):
        (stages / engine / f"attempt-{attempt}").mkdir(parents=True)

    assert launch.launches(tmp_path) == {
        "engine-1": [
            stages / "engine-1" / "attempt-2" / "engine-1",
            stages / "engine-1" / "attempt-10" / "engine-1",
        ],
        "engine-2": [stages / "engine-2" / "attempt-1" / "engine-2"],
    }


def test_router_token_draws_a_private_token_once(tmp_path):
    first = launch.router_token(tmp_path)

    assert launch.router_token(tmp_path) == first
    assert stat.S_IMODE((tmp_path / launch.ROUTER_TOKEN_FILE).stat().st_mode) == 0o600


def test_router_token_takes_the_exported_token(tmp_path, monkeypatch):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", "ab" * 32)

    assert launch.router_token(tmp_path) == "ab" * 32
    assert not (tmp_path / launch.ROUTER_TOKEN_FILE).exists()


@pytest.mark.parametrize("source", ["environment", "file"])
def test_router_token_refuses_a_token_without_enough_entropy(tmp_path, monkeypatch, source):
    if source == "environment":
        monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", "short")
    else:
        (tmp_path / launch.ROUTER_TOKEN_FILE).write_text("short\n")

    with pytest.raises(ValueError, match="at least 32 random bytes"):
        launch.router_token(tmp_path)


@pytest.mark.parametrize(
    ("fleet", "seconds"),
    [(None, 40), ({"serving": {"graceful_timeout_s": 5}}, 15)],
    ids=["default", "graceful-timeout"],
)
def test_the_router_gets_its_graceful_timeout_plus_10_seconds_to_stop(tmp_path, fleet, seconds):
    if fleet is not None:
        write_json(tmp_path / "fleet.json", fleet)

    assert launch.supervisor(tmp_path, "router").grace_seconds == seconds


def test_verification_is_none_for_a_run_without_a_record(tmp_path):
    assert launch.verification(tmp_path) is None


@pytest.mark.parametrize(
    ("stage_graph", "order"),
    [
        (graph.DIRECT_GRAPH, ("package", "engine-start", "profile", "router-start", "verify")),
        (
            graph.LAUNCHED_GRAPH,
            (
                "package",
                "engine-prepare",
                "engine-check",
                "engine-start",
                "attest-capture",
                "sidecar-start",
                "finalize-fleet",
                "profile",
                "router-start",
                "verify",
            ),
        ),
    ],
    ids=["direct", "launched"],
)
def test_the_stage_graphs_run_the_documented_stages_in_order(stage_graph, order):
    assert stage_graph.order() == order
