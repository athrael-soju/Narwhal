"""Test the `narwhal config validate` and `narwhal config inspect` commands."""

from __future__ import annotations

import json

import pytest

from narwhal import command
from narwhal.config.cli import main
from narwhal.config.inspection import inspect_config
from narwhal.config.loading import load


@pytest.mark.parametrize("entry", [main, command.main], ids=["config", "narwhal-root"])
def test_validate_reports_the_absolute_fleet_path_and_engine_count(
    fleet, write_fleet, tmp_path, monkeypatch, capsys, entry
):
    path = write_fleet(fleet)
    monkeypatch.chdir(tmp_path)
    argv = ["validate", "--fleet", path.name]

    status = entry(argv if entry is main else ["config", *argv])

    out, err = capsys.readouterr()
    assert (status, err) == (0, "")
    assert str(path.resolve()) in out
    assert "2 engines" in out


def test_inspect_prints_the_effective_configuration(fleet, write_fleet, capsys):
    path = write_fleet(fleet)

    status = main(["inspect", "--fleet", str(path)])

    assert status == 0
    assert json.loads(capsys.readouterr().out) == inspect_config(load(path), path)


@pytest.mark.parametrize("action", ["validate", "inspect"])
@pytest.mark.parametrize("placement", ["first", "last"])
def test_json_format_writes_one_result_holding_the_effective_configuration(
    fleet, write_fleet, capsys, action, placement
):
    path = write_fleet(fleet)
    argv = [action, "--fleet", str(path)]

    status = main(
        ["--format", "json", *argv] if placement == "first" else [*argv, "--format", "json"]
    )

    result = json.loads(capsys.readouterr().out)
    assert (status, result["status"], result["errors"]) == (0, "success", [])
    assert result["operation"] == f"config {action}"
    assert result["data"] == inspect_config(load(path), path)


@pytest.mark.parametrize("action", ["validate", "inspect"])
@pytest.mark.parametrize(
    ("settings", "cause"),
    [(None, "missing.json"), ({"slo.ttft_s": 0}, "slo.ttft_s"), ({"engines": []}, "engines")],
    ids=["missing", "out-of-range", "no-engines"],
)
def test_a_fleet_file_that_fails_to_load_exits_with_status_2_naming_the_path_and_cause(
    fleet_with, tmp_path, capsys, action, settings, cause
):
    path = tmp_path / "missing.json" if settings is None else fleet_with(settings)

    status = main([action, "--fleet", str(path)])

    out, err = capsys.readouterr()
    assert (status, out) == (2, "")
    assert f"config {action}" in err
    assert str(path) in err
    assert cause in err


def test_validate_needs_neither_the_engines_nor_the_engine_key(
    complete_fleet, write_fleet, monkeypatch
):
    monkeypatch.delenv("NARWHAL_TEST_ENGINE_KEY", raising=False)

    assert main(["validate", "--fleet", str(write_fleet(complete_fleet))]) == 0


@pytest.mark.parametrize(
    ("settings", "code"),
    [({"slo.ttft_s": 0}, "invalid_input"), (None, "input_missing")],
    ids=["invalid", "missing"],
)
def test_json_format_reports_a_fleet_that_fails_to_load_as_invalid_input(
    fleet_with, tmp_path, capsys, settings, code
):
    path = tmp_path / "missing.json" if settings is None else fleet_with(settings)

    status = main(["validate", "--fleet", str(path), "--format", "json"])

    result = json.loads(capsys.readouterr().out)
    assert (status, result["status"], result["errors"][0]["code"]) == (2, "invalid_input", code)
    assert not result["data"]


@pytest.mark.parametrize(
    ("argv", "code"),
    [(["inspect", "--help"], 0), ([], 2), (["frobnicate"], 2), (["validate"], 2)],
    ids=["help", "no-action", "unknown-action", "no-fleet"],
)
def test_help_and_argument_errors_exit_with_a_usage_message(capsys, argv, code):
    with pytest.raises(SystemExit) as excinfo:
        main(argv)

    assert excinfo.value.code == code
    assert "usage:" in "".join(capsys.readouterr())
