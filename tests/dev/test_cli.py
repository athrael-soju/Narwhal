"""Test the options, retired subcommands and failures of `narwhal dev`."""

from __future__ import annotations

import json

import pytest

from narwhal.command import main

from .conftest import write_json


def result(capsys: pytest.CaptureFixture[str]) -> dict:
    """Read the command result printed by a `--format json` run."""
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("argv", "replacement"),
    [
        (["dev", "setup"], "narwhal deploy init --target local"),
        (["dev", "up", "--instance", "runs/a"], "narwhal deploy run --target local --run runs/a"),
        (["dev", "status"], "narwhal deploy status --target local"),
        (["dev", "down", "--remove"], "narwhal deploy down --target local --delete"),
        (["--format", "text", "dev", "verify"], "whose last stage verifies the fleet"),
    ],
    ids=["setup", "up-instance", "status", "down-remove", "verify-after-format"],
)
def test_a_retired_subcommand_exits_2_naming_its_replacement(capsys, argv, replacement):
    status = main(argv)

    assert status == 2
    assert replacement in capsys.readouterr().err


def test_a_retired_subcommand_records_invalid_input_in_json(capsys):
    status = main(["--format", "json", "dev", "init"])

    found = result(capsys)
    assert (status, found["operation"], found["status"]) == (2, "dev init", "invalid_input")


def test_the_retired_instance_option_names_the_run_option(tmp_path, capsys):
    status = main(["dev", "watch", "--instance", str(tmp_path)])

    assert status == 2
    assert f"--run {tmp_path}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "option"),
    [
        (["watch", "--interval", "0"], "--interval"),
        (["demo", "--interval", "nan"], "--interval"),
        (["demo", "--concurrency", "0"], "--concurrency"),
        (["demo", "--phase-seconds", "-1"], "--phase-seconds"),
        (["ask"], "--repeat"),
        (["ask", "hi", "--max-tokens", "0"], "--max-tokens"),
    ],
    ids=["interval", "interval-nan", "concurrency", "phase-seconds", "no-prompt", "max-tokens"],
)
def test_an_option_out_of_range_is_an_argument_error(capsys, argv, option):
    status = main(["--format", "json", "dev", *argv])

    error = result(capsys)["errors"][0]
    assert (status, error["code"]) == (2, "invalid_arguments")
    assert option in error["message"]


def test_a_run_directory_without_a_fleet_names_the_command_that_starts_one(tmp_path, capsys):
    status = main(["dev", "ask", "hi", "--run", str(tmp_path)])

    assert status == 2
    assert f"deploy run --target local --run {tmp_path}" in capsys.readouterr().err


def test_json_format_reports_a_missing_fleet_as_missing_input(tmp_path, capsys):
    status = main(["--format", "json", "dev", "watch", "--run", str(tmp_path)])

    found = result(capsys)
    assert (status, found["errors"][0]["code"]) == (2, "input_missing")


def test_an_instance_from_another_python_environment_exits_2(launched, capsys):
    root = launched()
    instance = json.loads((root / "instance.json").read_text())
    write_json(root / "instance.json", {**instance, "python_executable": "/usr/bin/true"})

    assert main(["dev", "ask", "hi", "--run", str(root)]) == 2
    assert "load instance" in capsys.readouterr().err


def test_an_unreadable_lifecycle_record_exits_2_naming_the_field(launched, capsys):
    root = launched()
    write_json(root / "lifecycle.json", {"run": 1, "phase": "ready", "processes": []})

    assert main(["dev", "ask", "hi", "--run", str(root)]) == 2
    assert "load lifecycle" in capsys.readouterr().err


def test_ask_exits_1_for_a_fleet_that_is_not_up(launched, capsys):
    root = launched(phase=None)

    assert main(["dev", "ask", "hi", "--run", str(root)]) == 1
    assert "this one is stopped" in capsys.readouterr().err


def test_demo_refuses_setup_options_for_a_run_directory_with_a_fleet_file(
    tmp_path, fleet_file, capsys
):
    root = tmp_path / "run"
    fleet_file(root)

    status = main(["dev", "demo", "--run", str(root), "--engine-count", "3"])

    assert status == 2
    assert "spec.local" in capsys.readouterr().err


def test_demo_refuses_a_model_no_installed_template_serves(tmp_path, capsys):
    status = main(["dev", "demo", "--run", str(tmp_path), "--model-name", "gpt-2"])

    assert status == 1
    assert "no installed template serves gpt-2" in capsys.readouterr().err
    assert not (tmp_path / "fleet.yaml").exists()
