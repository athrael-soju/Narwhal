"""Tests for JSON command results: status, exit code, artifacts, errors and redaction."""

from __future__ import annotations

import argparse
import os
import subprocess
from typing import ClassVar

import httpx
import pytest

from narwhal import command_results as results
from narwhal.contracts import COMMAND_RESULT, validate_document
from narwhal.redaction import REDACTED


class StageTimeout(RuntimeError):
    """Timeout error that carries a stage and a context."""

    stage = "launch"
    context: ClassVar[dict[str, str]] = {"engine": "e0"}


class Cancelled(KeyboardInterrupt):
    """Interrupt that carries a stage."""

    stage = "launch"


def parse(argv: list[str]) -> int:
    """Command that requires `--fleet`."""
    parser = argparse.ArgumentParser(prog="narwhal-test")
    parser.add_argument("--fleet", required=True)
    parser.parse_args(argv)
    return 0


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--format", "json", "run"], (["run"], True)),
        (["run", "--format=json"], (["run"], True)),
        (["--format=json", "--format", "text"], ([], False)),
        (["--format", "yaml"], (["--format", "yaml"], False)),
        (["run", "--", "--format", "json"], (["run", "--", "--format", "json"], False)),
    ],
    ids=["json", "json-equals", "last-wins", "unknown-format-kept", "after-separator"],
)
def test_output_arguments_strips_the_format_option(argv, expected):
    assert results.output_arguments(argv) == expected


def test_text_mode_runs_the_command_without_a_result(capsys):
    seen = []

    def callback(argv):
        seen.append((argv, results.json_mode()))
        results.set_data({"ignored": True})
        return 1

    assert results.invoke("narwhal-test", ["--format", "text", "run"], callback) == 1
    assert seen == [(["run"], False)]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("code", "selected", "status", "exit_code"),
    [
        (0, None, "success", 0),
        (1, None, "failed_gate", 1),
        (2, None, "invalid_input", 2),
        (5, None, "error", 4),
        (0, "degraded", "degraded", 3),
        (0, "interrupted", "interrupted", 130),
    ],
)
def test_the_return_code_or_selected_status_sets_the_documented_exit_code(
    run_json, code, selected, status, exit_code
):
    seen = []

    def callback(argv):
        seen.append((argv, results.json_mode()))
        if selected:
            results.set_status(selected)
        return code

    returned, result, _ = run_json(callback, ["run"])

    assert seen == [(["run"], True)]
    assert validate_document(result, COMMAND_RESULT) == 1
    assert (returned, result["status"], result["exit_code"]) == (exit_code, status, exit_code)
    assert result["command"] == "narwhal-test"
    assert [error["code"] for error in result["errors"]] == ([status] if code else [])


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (FileNotFoundError("no fleet.json"), "invalid_input", "input_missing"),
        (FileExistsError("out exists"), "invalid_input", "output_exists"),
        (PermissionError("denied"), "error", "permission_denied"),
        (KeyError("engine"), "invalid_input", "invalid_input"),
        (TimeoutError(), "error", "stage_timeout"),
        (subprocess.TimeoutExpired(["ssh"], 5), "error", "stage_timeout"),
        (StageTimeout("launch took too long"), "error", "stage_timeout"),
        (httpx.ConnectError("refused"), "error", "engine_http_error"),
        (RuntimeError("broken"), "error", "operation_failed"),
        (KeyboardInterrupt(), "interrupted", "interrupted"),
        (Cancelled(), "interrupted", "stage_cancelled"),
    ],
    ids=lambda value: value if isinstance(value, str) else type(value).__name__,
)
def test_an_exception_becomes_its_documented_status_and_error_code(run_json, error, status, code):
    def callback(argv):
        raise error

    returned, result, err = run_json(callback)

    assert (returned, result["status"]) == (results.EXIT_CODES[status], status)
    row = result["errors"][0]
    assert (row["code"], row["stage"]) == (code, getattr(error, "stage", "run"))
    assert row.get("context") == getattr(error, "context", None)
    assert (str(error) or status) in err


def test_an_argument_error_is_invalid_arguments_naming_the_option(run_json):
    returned, result, err = run_json(parse)

    error = result["errors"][0]
    assert (returned, result["status"]) == (2, "invalid_input")
    assert (error["code"], error["stage"], error["field"]) == (
        "invalid_arguments",
        "arguments",
        "--fleet",
    )
    assert "usage:" in err


def test_help_is_a_success_written_to_standard_error(run_json):
    returned, result, err = run_json(parse, ["--help"])

    assert (returned, result["status"], result["errors"]) == (0, "success", [])
    assert "--fleet" in err


def test_the_result_carries_the_operation_data_and_recorded_errors(run_json):
    context = {"stage": "verify", "engine": "e1", "field": "engines", "context": {"n": 1}}

    def callback(argv):
        results.set_operation("deploy status")
        results.set_data({"run": "runs/r1"})
        results.set_data({"locked": False})
        results.record_error("engine_unhealthy", "e1 failed", **context)
        results.set_status("failed_gate")
        return 1

    _, result, _ = run_json(callback)

    assert result["operation"] == "deploy status"
    assert result["data"] == {"run": "runs/r1", "locked": False}
    assert result["errors"] == [
        {"code": "engine_unhealthy", "message": "e1 failed", "command": "narwhal-test", **context}
    ]


def test_each_artifact_reports_whether_the_command_created_updated_kept_or_lost_it(
    run_json, tmp_path
):
    paths = {state: tmp_path / state for state in ("created", "updated", "existing", "missing")}
    for state in ("updated", "existing", "missing"):
        paths[state].write_text("before")
    os.utime(paths["updated"], ns=(0, 0))

    def callback(argv):
        for state, path in paths.items():
            results.add_artifact(state, path)
        paths["created"].write_text("new")
        paths["updated"].write_text("after")
        paths["missing"].unlink()
        return 0

    _, result, _ = run_json(callback)

    assert result["artifacts"] == [
        {"kind": state, "path": str(path), "state": state} for state, path in paths.items()
    ]


def test_the_result_and_diagnostics_redact_credentials_and_keep_identifiers(run_json, monkeypatch):
    monkeypatch.setenv("NARWHAL_TEST_PROTECTED", "plain-but-private")
    kept = {"schema": "narwhal.fleet", "image_digest": "a" * 64, "api_key_env": "HF_KEY"}

    def callback(argv):
        results.protect_environment("NARWHAL_TEST_PROTECTED")
        print("token=abc and plain-but-private")
        results.set_data({**kept, "engine_key": "k1", "note": "k1 plain-but-private"})
        raise ValueError("bad value plain-but-private")

    _, result, err = run_json(callback)

    assert result["data"] == {**kept, "engine_key": REDACTED, "note": f"{REDACTED} {REDACTED}"}
    assert result["errors"][0]["message"] == f"bad value {REDACTED}"
    assert "plain-but-private" not in err
    assert "abc" not in err


def test_output_a_child_process_writes_goes_to_standard_error(run_json):
    def callback(argv):
        os.write(1, b"child stdout\n")
        os.write(2, b"child stderr\n")
        return 0

    returned, result, err = run_json(callback)

    assert (returned, result["status"]) == (0, "success")
    assert "child stdout\nchild stderr\n" in err
