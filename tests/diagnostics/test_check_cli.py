"""Tests for the narwhal-check options, print modes and exit statuses."""

from __future__ import annotations

import json

import pytest

from narwhal.contracts import manifest
from narwhal.diagnostics.check.cli import main

FLEET = "--fleet f.json"
CALIBRATE = f"{FLEET} --calibrate-first-token --input-tokens 128 --observation-timeout-s 5"
OUTPUT = f"{FLEET} --check-output --router-url http://r --journal j.jsonl"


@pytest.mark.parametrize(
    ("argv", "identifier"),
    [
        pytest.param("", "--fleet", id="no-fleet"),
        pytest.param(f"{FLEET} --calibrate-first-token", "--input-tokens", id="calibration-inputs"),
        pytest.param(CALIBRATE, "--calibration-out", id="calibration-out"),
        pytest.param(f"{CALIBRATE} --calibration-out c.json --ring", "mesh", id="calibration-ring"),
        pytest.param(
            f"{CALIBRATE} --calibration-out c.json --evidence-out e.json",
            "exclusive",
            id="evidence",
        ),
        pytest.param(
            f"{CALIBRATE} --calibration-out c.json --router-url ftp://r",
            "--router-url",
            id="router",
        ),
        pytest.param(f"{FLEET} --samples 50", "--calibrate-first-token", id="samples-alone"),
        pytest.param(f"{FLEET} --pairs-with p0", "--calibrate-first-token", id="pairs-with-alone"),
        pytest.param(f"{FLEET} --evidence-out e.json --no-kv", "full KV mesh", id="evidence-no-kv"),
        pytest.param(
            f"{FLEET} --evidence-out e.json --verify-evidence v.json",
            "--verify",
            id="both-evidence",
        ),
        pytest.param(
            f"{FLEET} --verify-evidence v.json --metrics-url http://h:1", "--metrics", id="verify"
        ),
        pytest.param(f"{FLEET} --check-output", "--journal", id="output-inputs"),
        pytest.param(f"{FLEET} --journal j.jsonl", "--check-output", id="journal-alone"),
        pytest.param(f"{OUTPUT} --ring", "--check-output can only be used with", id="output-ring"),
    ],
)
def test_conflicting_or_incomplete_options_exit_2_with_a_usage_error(capsys, argv, identifier):
    with pytest.raises(SystemExit) as excinfo:
        main(argv.split())

    assert excinfo.value.code == 2
    assert identifier in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["--print-example-config"], id="alone"),
        pytest.param(
            ["--print-example-config", "--print-contract-versions"], id="with-contract-versions"
        ),
    ],
)
def test_print_example_config_prints_the_packaged_fleet_without_loading_one(capsys, argv):
    assert main(argv) == 0

    assert json.loads(capsys.readouterr().out)["schema"] == "narwhal.fleet"


def test_print_contract_versions_prints_the_interface_registry(capsys):
    assert main(["--print-contract-versions"]) == 0

    assert json.loads(capsys.readouterr().out) == manifest()


def test_a_fleet_that_fails_to_load_exits_2_naming_its_path(tmp_path, capsys):
    path = tmp_path / "missing.json"

    status = main(["--fleet", str(path)])

    assert status == 2
    assert str(path) in capsys.readouterr().err


@pytest.mark.parametrize(
    ("extra", "skipped"),
    [pytest.param([], "fewer than two", id="kv"), pytest.param(["--no-kv"], "--no-kv", id="no-kv")],
)
def test_preflight_fails_engines_that_do_not_answer_health(
    fleet, write_fleet, closed_url, capsys, extra, skipped
):
    path = write_fleet(fleet, {"engines.0.url": closed_url, "engines.1.url": closed_url})

    status = main(["--fleet", str(path), "--format", "json", *extra])

    result = json.loads(capsys.readouterr().out)
    assert (status, result["status"]) == (1, "failed_gate")
    assert {"p0 /health did not answer 200", "d0 /health did not answer 200"} <= set(
        result["data"]["failed"]
    )
    assert any(skipped in line for line in result["data"]["skipped"])
    assert result["data"]["first_token_calibration"]["status"] == "uncalibrated"
    assert {error["code"] for error in result["errors"]} == {"gate_failed"}


def test_verify_evidence_exits_1_naming_an_unreadable_evidence_file(
    fleet, write_fleet, tmp_path, capsys
):
    path = write_fleet(fleet)
    evidence = tmp_path / "evidence.json"

    status = main(["--fleet", str(path), "--verify-evidence", str(evidence), "--format", "json"])

    result = json.loads(capsys.readouterr().out)
    assert (status, result["operation"], result["status"]) == (1, "verify-evidence", "failed_gate")
    assert result["errors"][0]["code"] == "evidence_gate_failed"
    assert "unreadable" in result["data"]["failed"][0]


def test_evidence_out_over_an_existing_file_exits_2(fleet, contract, write_fleet, tmp_path, capsys):
    path = write_fleet(fleet, {"engine_contract": contract})
    evidence = tmp_path / "evidence.json"
    evidence.write_text("{}")

    status = main(["--fleet", str(path), "--evidence-out", str(evidence)])

    assert status == 2
    assert "already exists" in capsys.readouterr().err


def test_a_calibration_with_a_router_url_needs_the_control_token(
    write_fleet, fleet, tmp_path, monkeypatch, capsys
):
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN", raising=False)
    path = write_fleet(fleet)
    argv = [*CALIBRATE.replace("f.json", str(path)).split(), "--router-url", "http://router:9000"]

    status = main([*argv, "--calibration-out", str(tmp_path / "c.json")])

    assert status == 2
    assert "NARWHAL_ROUTER_TOKEN" in capsys.readouterr().err


def test_check_output_ignores_tool_metrics_url_env(
    write_fleet, fleet, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_TOOL_METRICS_URL", "not-a-url")
    path = write_fleet(fleet)
    missing = tmp_path / "missing.jsonl"

    status = main(
        [
            "--fleet",
            str(path),
            "--check-output",
            "--router-url",
            "http://127.0.0.1:8000",
            "--journal",
            str(missing),
        ]
    )

    assert status == 2
    assert "is not a journal file" in capsys.readouterr().err
