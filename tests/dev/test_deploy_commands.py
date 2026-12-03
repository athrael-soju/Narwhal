"""Tests for the `narwhal deploy` actions of the local target."""

from __future__ import annotations

import json

import pytest
import yaml

from narwhal.command import main
from narwhal.dev import target

from .conftest import DEAD, write_json


def deploy(*argv: str) -> int:
    """Run `narwhal deploy` with the arguments."""
    return main(["deploy", *argv])


def test_init_writes_the_fleet_file_with_the_options_as_fields(
    tmp_path, direct_template, archive, model_bytes, capsys
):
    template = write_json(tmp_path / "t.json", direct_template)
    model = tmp_path / "m.gguf"
    model.write_bytes(model_bytes)
    root = tmp_path / "run"
    (root / "assets").mkdir(parents=True)
    (root / "assets" / "engine.tar.gz").write_bytes(archive)

    status = deploy(
        "init", "--target", "local", "--run", str(root), "--template", str(template),
        "--engine-count", "3", "--port-base", "30000", "--model", str(model),
    )  # fmt: skip

    local = yaml.safe_load((root / target.FLEET_FILE).read_text())["spec"]["local"]
    assert status == 0
    assert (local["engineCount"], local["portBase"], local["model"]) == (3, 30000, str(model))
    assert f"narwhal deploy plan --target local --run {root}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "option",
    [["--hosts", "h1"], ["--router-pair"], ["--name", "fleet-a"]],
    ids=["hosts", "pair", "name"],
)
def test_init_refuses_an_option_of_another_target(tmp_path, capsys, option):
    status = deploy("init", "--target", "local", "--run", str(tmp_path / "run"), *option)

    assert status == 2
    assert option[0] in capsys.readouterr().err
    assert not (tmp_path / "run").exists()


def test_init_refuses_an_unknown_template_by_name(tmp_path, capsys):
    status = deploy("init", "--target", "local", "--run", str(tmp_path), "--template", "nope")

    assert status == 2
    assert "no installed template is named nope" in capsys.readouterr().err


def test_plan_lists_each_stage_that_run_would_run(tmp_path, fleet_file, capsys):
    root = tmp_path / "run"
    fleet_file(root)

    status = deploy("plan", "--target", "local", "--run", str(root))

    out = capsys.readouterr().out
    assert status == 0
    assert all(f"{stage}: runs" in out for stage in target.DIRECT_GRAPH.order())


def test_plan_fails_its_gate_while_a_fleet_with_other_settings_is_up(launched, fleet_file, capsys):
    root = launched(processes=[{"name": "router", "identity": DEAD}], router_fleet=False)
    fleet_file(root)

    status = main(["--format", "json", "deploy", "plan", "--target", "local", "--run", str(root)])

    error = json.loads(capsys.readouterr().out)["errors"][0]
    assert (status, error["code"], error["stage"]) == (1, "gate_failed", "plan")
    assert "deploy down --target local" in error["message"]


def test_plan_refuses_a_run_directory_without_a_fleet_file(tmp_path, capsys):
    assert deploy("plan", "--target", "local", "--run", str(tmp_path)) == 2
    assert "deploy init --target local" in capsys.readouterr().err


def test_status_reports_a_run_directory_without_an_instance_as_stopped(tmp_path, capsys):
    status = main(
        ["--format", "json", "deploy", "status", "--target", "local", "--run", str(tmp_path)]
    )

    result = json.loads(capsys.readouterr().out)
    assert (status, result["data"]["state"]) == (0, "stopped")


def test_status_exits_3_for_a_degraded_fleet_and_names_its_problems(launched, capsys):
    root = launched(processes=[{"name": "router", "identity": DEAD}], router_fleet=False)

    status = deploy("status", "--target", "local", "--run", str(root))

    out = capsys.readouterr().out
    assert status == 3
    assert f"{root}: degraded" in out
    assert "router process identity expired" in out


def test_down_stops_the_fleet_and_reports_it_stopped(launched, capsys):
    root = launched(processes=[{"name": "router", "identity": DEAD}])

    status = deploy("down", "--target", "local", "--run", str(root))

    assert status == 0
    assert f"{root}: stopped" in capsys.readouterr().out


def test_down_exits_4_when_the_lifecycle_record_is_unreadable(launched, capsys):
    root = launched()
    write_json(root / "lifecycle.json", {"run": "r", "phase": "ready", "processes": {}})

    assert deploy("down", "--target", "local", "--run", str(root)) == 4
    assert "processes" in capsys.readouterr().err


def test_down_with_delete_refuses_a_directory_with_foreign_files(tmp_path, fleet_file, capsys):
    root = tmp_path / "run"
    fleet_file(root)
    (root / "notes.txt").write_text("")

    status = deploy("down", "--target", "local", "--run", str(root), "--delete")

    assert status == 2
    assert "notes.txt" in capsys.readouterr().err
    assert root.is_dir()


def test_plan_checks_each_recorded_stage_of_a_fleet_that_is_up(tmp_path, prepared, capsys):
    prepared()
    root = tmp_path / "run"
    (root / "run-1").mkdir()
    processes = [{"name": "router", "identity": DEAD}]
    write_json(
        root / "lifecycle.json",
        {"run": str(root / "run-1"), "phase": "ready", "processes": processes},
    )

    status = main(["--format", "json", "deploy", "plan", "--target", "local", "--run", str(root)])

    data = json.loads(capsys.readouterr().out)["data"]
    assert (status, data["instance"]) == (0, "reused")
    assert [row["stage"] for row in data["stages"] if row["runs"]] == list(
        target.DIRECT_GRAPH.order()
    )
