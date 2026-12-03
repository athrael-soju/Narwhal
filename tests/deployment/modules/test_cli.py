"""Test how `narwhal deploy` checks its options before it reaches a host or cluster."""

from __future__ import annotations

import json

import pytest

from narwhal import command
from narwhal.deployment import kubernetes_controller


@pytest.fixture(autouse=True)
def empty_directory(tmp_path, monkeypatch):
    """Run each command in an empty working directory."""
    monkeypatch.chdir(tmp_path)


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        pytest.param(["plan"], "write it with narwhal deploy init", id="plan-without-fleet"),
        pytest.param(["run"], "give run --hosts", id="run-without-fleet"),
        pytest.param(
            ["plan", "--target", "kubernetes"], "deploy/layouts/kubernetes", id="kubernetes"
        ),
        pytest.param(["plan", "--target", "local", "--trial", "w"], "--trial", id="local-trial"),
        pytest.param(
            ["down", "--target", "local", "--concurrency", "2"], "--concurrency", id="local-down"
        ),
        pytest.param(
            ["down", "--target", "kubernetes", "--concurrency", "2", "--run", "r"],
            "--concurrency applies on SSH hosts",
            id="kubernetes-concurrency",
        ),
        pytest.param(["down", "--delete", "--run", "r", "--fleet", "f"], "--delete", id="delete"),
        pytest.param(
            ["status", "--namespace", "n", "--run", "r", "--fleet", "f"],
            "--namespace",
            id="namespace",
        ),
        pytest.param(
            ["run", "--alongside", "--run", "r", "--fleet", "f"], "--alongside", id="alongside"
        ),
        pytest.param(
            ["run", "--hosts", "h", "--target", "kubernetes"],
            "--hosts: these write the fleet file of SSH hosts",
            id="first-run-on-kubernetes",
        ),
    ],
)
def test_a_stage_action_refuses_options_of_another_target(capsys, argv, named):
    status = command.main(["deploy", *argv])

    assert status == 2
    assert named in capsys.readouterr().err


def test_run_refuses_first_run_options_beside_an_existing_fleet(tmp_path, capsys):
    (tmp_path / "fleet.yaml").write_text("kind: NarwhalFleet\n")

    status = command.main(["deploy", "run", "--fleet", "fleet.yaml", "--hosts", "h"])

    assert status == 2
    assert "fleet.yaml exists" in capsys.readouterr().err


def test_json_format_reports_a_refused_option_as_invalid_input(capsys):
    status = command.main(["--format", "json", "deploy", "plan"])

    result = json.loads(capsys.readouterr().out)
    assert (status, result["status"]) == (2, "invalid_input")
    assert result["errors"][0]["code"] == "invalid_input"
    assert "--fleet" in result["errors"][0]["message"]


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        (["tunnel", "--forward", "70000:1"], "between 1 and 65535"),
        (["tunnel", "--forward", "80"], "LOCAL_PORT:REMOTE_PORT"),
        (["cache-groups", "--out", "o", "--run", "r", "--cache-layout", "router=x"], "ROLE=PATH"),
        (["down", "--concurrency", "0"], "at least 1"),
        (["down", "--concurrency", "x"], "whole number"),
        (["init", "--gpus-per-engine", "0"], "whole number of GPUs"),
    ],
    ids=["port-range", "port-pair", "role-file", "concurrency", "concurrency-text", "gpus"],
)
def test_an_option_value_out_of_range_is_a_usage_error(capsys, argv, named):
    with pytest.raises(SystemExit) as excinfo:
        command.main(["deploy", *argv])

    assert excinfo.value.code == 2
    assert named in capsys.readouterr().err


def test_controller_refuses_unreadable_settings(tmp_path):
    with pytest.raises(ValueError, match=r"missing\.json"):
        kubernetes_controller.main(["--settings", str(tmp_path / "missing.json")])


def test_controller_needs_the_pod_name(tmp_path, monkeypatch, capsys):
    settings = tmp_path / "controller.json"
    settings.write_text(
        json.dumps(
            {
                "stateClaim": "state",
                "engineServiceAccount": "engine",
                "admissionPolicy": "policy",
                "image": "registry.example/narwhal@sha256:" + "a" * 64,
            }
        )
    )
    monkeypatch.delenv(kubernetes_controller.POD_NAME_ENV, raising=False)

    with pytest.raises(SystemExit) as excinfo:
        kubernetes_controller.main(["--settings", str(settings), "--state", str(tmp_path)])

    assert excinfo.value.code == 2
    assert kubernetes_controller.POD_NAME_ENV in capsys.readouterr().err
