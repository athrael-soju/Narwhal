"""The `narwhal config validate` and `narwhal config inspect` command."""

from __future__ import annotations

import json

import pytest

from narwhal import command
from narwhal.config.cli import main
from narwhal.config.inspection import inspect_config
from narwhal.config.loading import load


@pytest.mark.parametrize("output", [[], ["--format", "text"]], ids=["default", "text"])
def test_validate_reports_the_absolute_fleet_path_and_engine_count(
    fleet, write_fleet, tmp_path, monkeypatch, capsys, output
):
    path = write_fleet(fleet)
    monkeypatch.chdir(tmp_path)

    status = main(["validate", "--fleet", path.name, *output])

    out, err = capsys.readouterr()
    assert status == 0
    assert str(path.resolve()) in out
    assert "2 engines" in out
    assert err == ""


def test_inspect_prints_the_effective_configuration(fleet, write_fleet, capsys):
    path = write_fleet(fleet)

    status = main(["inspect", "--fleet", str(path)])

    assert status == 0
    assert json.loads(capsys.readouterr().out) == inspect_config(load(path), path)


@pytest.mark.parametrize("action", ["validate", "inspect"])
@pytest.mark.parametrize("placement", ["before-action", "after-options"])
def test_json_format_writes_one_result_holding_the_effective_configuration(
    fleet, write_fleet, capsys, action, placement
):
    path = write_fleet(fleet)
    arguments = [action, "--fleet", str(path)]
    argv = ["--format", "json", *arguments]
    if placement == "after-options":
        argv = [*arguments, "--format", "json"]

    status = main(argv)

    result = json.loads(capsys.readouterr().out)
    assert status == 0
    assert (result["operation"], result["status"], result["exit_code"], result["errors"]) == (
        f"config {action}",
        "success",
        0,
        [],
    )
    assert result["data"] == inspect_config(load(path), path)


@pytest.mark.parametrize("action", ["validate", "inspect"])
@pytest.mark.parametrize("name", ["missing.json", "."], ids=["missing", "directory"])
def test_an_unreadable_fleet_path_fails_with_status_2(tmp_path, capsys, action, name):
    path = tmp_path / name

    status = main([action, "--fleet", str(path)])

    out, err = capsys.readouterr()
    assert status == 2
    assert out == ""
    assert f"config {action}" in err
    assert str(path) in err


@pytest.mark.parametrize(
    ("settings", "cause"),
    [
        ({"mystery": 1}, "mystery"),
        ({"slo.tpot_s": float("nan")}, "NaN"),
        ({"slo.ttft_s": 0}, "slo.ttft_s"),
        ({"engines.0.url": "${NARWHAL_TEST_UNSET}"}, "NARWHAL_TEST_UNSET"),
    ],
    ids=["unknown-key", "nan", "out-of-range", "unset-endpoint-variable"],
)
def test_an_invalid_fleet_file_fails_with_status_2_naming_the_path_and_cause(
    fleet_with, monkeypatch, capsys, settings, cause
):
    monkeypatch.delenv("NARWHAL_TEST_UNSET", raising=False)
    path = fleet_with(settings)

    status = main(["validate", "--fleet", str(path)])

    out, err = capsys.readouterr()
    assert status == 2
    assert out == ""
    assert str(path) in err
    assert cause in err


def test_validate_needs_neither_the_engines_nor_the_engine_key(
    complete_fleet, write_fleet, monkeypatch
):
    monkeypatch.delenv("NARWHAL_TEST_ENGINE_KEY", raising=False)

    assert main(["validate", "--fleet", str(write_fleet(complete_fleet))]) == 0


def test_json_format_reports_an_invalid_fleet_as_invalid_input(fleet_with, capsys):
    status = main(["validate", "--fleet", str(fleet_with({"slo.ttft_s": 0})), "--format", "json"])

    result = json.loads(capsys.readouterr().out)
    assert (status, result["status"], result["exit_code"]) == (2, "invalid_input", 2)
    assert result["errors"][0]["code"] == "invalid_input"
    assert "slo.ttft_s" in result["errors"][0]["message"]
    assert not result["data"]


def test_json_format_reports_a_missing_fleet_file_as_missing_input(tmp_path, capsys):
    status = main(["inspect", "--fleet", str(tmp_path / "missing.json"), "--format", "json"])

    result = json.loads(capsys.readouterr().out)
    assert (status, result["status"]) == (2, "invalid_input")
    assert result["errors"][0]["code"] == "input_missing"


@pytest.mark.parametrize(
    "argv",
    [[], ["frobnicate"], ["validate"], ["validate", "--fleet", "f.json", "--format", "yaml"]],
    ids=["no-action", "unknown-action", "no-fleet", "unknown-format"],
)
def test_an_argument_error_exits_with_status_2_and_a_usage_message(capsys, argv):
    with pytest.raises(SystemExit) as excinfo:
        main(argv)

    assert excinfo.value.code == 2
    assert "usage:" in capsys.readouterr().err


def test_json_format_reports_a_missing_fleet_option_as_an_argument_error(capsys):
    status = main(["validate", "--format", "json"])

    error = json.loads(capsys.readouterr().out)["errors"][0]
    assert status == 2
    assert (error["code"], error["field"]) == ("invalid_arguments", "--fleet")


@pytest.mark.parametrize("argv", [["--help"], ["validate", "--help"], ["inspect", "--help"]])
def test_help_exits_with_status_0(capsys, argv):
    with pytest.raises(SystemExit) as excinfo:
        main(argv)

    assert excinfo.value.code == 0


def test_the_narwhal_root_command_runs_the_config_actions(fleet, write_fleet, capsys):
    path = write_fleet(fleet)

    status = command.main(["config", "validate", "--fleet", str(path)])

    assert status == 0
    assert str(path.resolve()) in capsys.readouterr().out
