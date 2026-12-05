"""Tests for the output, exit statuses and options of `narwhal fleet`."""

from __future__ import annotations

import json

import httpx
import pytest

from narwhal import command
from narwhal.fleet.cli import relaunch_hint

from .conftest import HOLDER, STANDBY, TOKEN

DRAIN = "/narwhal/lifecycle/drain"


def test_status_prints_the_routers_the_members_and_the_lease(
    narwhal_fleet, fleet, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    fleet.state["ejected"].append("d0")

    status = narwhal_fleet("status")

    out = capsys.readouterr().out
    assert status == 0
    assert f"Router {HOLDER}: holds the lease, ready" in out
    assert f"Router {STANDBY}: not ready (shadowing)" in out
    assert "Lease epoch 3; membership generation 1" in out
    assert "d0: decode, active, out of placement, ejected" in out


def test_status_names_a_drain_once_in_the_state(narwhal_fleet, fleet, monkeypatch, capsys):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    fleet.state["draining"].append("d0")
    fleet.set("d0", state="drained", accepts_new=False)

    narwhal_fleet("status")

    assert "d0: decode, drained, out of placement\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("target", "named"),
    [("ssh", "narwhal deploy run --run /runs/r1"), ("kubernetes", "Delete its engine pod")],
)
def test_relaunch_hint_names_what_restarts_the_engine_on_each_target(target, named):
    assert named in relaunch_hint({"target": target, "run": "/runs/r1"}, "d0")


@pytest.mark.parametrize(
    ("scenario", "argv", "outcome"),
    [
        (lambda f: None, ["status"], ("success", 0, None)),
        (
            lambda f: f.ready.__setitem__(HOLDER, (503, {"reason": "whole-wave drain w1"})),
            ["status"],
            ("degraded", 3, "fleet_differs"),
        ),
        (
            lambda f: f.answers.__setitem__((DRAIN, "d0"), (409, {"error": "busy"})),
            ["drain", "d0"],
            ("failed_gate", 1, "router_refused"),
        ),
        (lambda f: f.down.update(f.urls), ["status"], ("error", 4, "no_controller")),
        (
            lambda f: f.answers.__setitem__((DRAIN, "d0"), httpx.ReadError("connection reset")),
            ["drain", "d0"],
            ("error", 4, "operation_failed"),
        ),
    ],
    ids=["ok", "degraded", "refused", "no-router", "no-answer"],
)
def test_each_outcome_has_its_documented_status_exit_code_and_error_code(
    narwhal_fleet, fleet, monkeypatch, capsys, scenario, argv, outcome
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    scenario(fleet)

    status = narwhal_fleet(*argv, "--format", "json")

    result = json.loads(capsys.readouterr().out)
    codes = [error["code"] for error in result["errors"]]
    assert (result["status"], status, codes[0] if codes else None) == outcome
    assert result["operation"] == f"fleet {argv[0]}"


def test_a_drain_carries_the_control_token_and_reports_a_refusal_on_stderr(
    narwhal_fleet, fleet, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    fleet.answers[DRAIN, "d0"] = (409, {"error": "engine_contract incomplete"})

    status = narwhal_fleet("drain", "d0")

    out, err = capsys.readouterr()
    assert status == 1
    assert fleet.sent[0][2] == f"Bearer {TOKEN}"
    assert f"drain d0 at {HOLDER}: refused" in out
    assert "narwhal: fleet drain:" in err
    assert "engine_contract incomplete" in err


@pytest.mark.parametrize("argv", [["drain", "d0"], ["status"], ["watch", "--once"]])
def test_an_action_without_a_control_token_is_invalid_input(narwhal_fleet, fleet, capsys, argv):
    status = narwhal_fleet(*argv)

    assert status == 2
    assert "NARWHAL_ROUTER_TOKEN" in capsys.readouterr().err
    assert fleet.sent == []


def test_watch_once_prints_a_frame_from_the_lease_holder(narwhal_fleet, monkeypatch, capsys):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    status = narwhal_fleet("watch", "--once", "--interval", "0.001")

    assert status == 0
    assert HOLDER in capsys.readouterr().out


def test_watch_without_a_router_that_answers_exits_4(narwhal_fleet, fleet, monkeypatch, capsys):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    fleet.down.update(fleet.urls)

    status = narwhal_fleet("watch", "--once", "--format", "json")

    result = json.loads(capsys.readouterr().out)
    assert (status, result["errors"][0]["code"]) == (4, "operation_failed")


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        (["status", "--target", "kubernetes", "--router", HOLDER], "--router"),
        (["drain", "d0", "--target", "kubernetes", "--namespace", "n", "--wait"], "--wait"),
        (["status", "--target", "kubernetes"], "--namespace"),
        (["watch", "--target", "kubernetes"], "Grafana"),
        (["status", "--namespace", "n"], "--target kubernetes"),
        (["status"], "--router"),
        (["status", "--router", HOLDER, "--run", "r1"], "--fleet"),
        (["reset", "--router", HOLDER], "--run"),
    ],
    ids=[
        "kubernetes-router",
        "kubernetes-wait",
        "kubernetes-unnamed",
        "kubernetes-watch",
        "ssh-namespace",
        "ssh-unnamed",
        "run-without-fleet",
        "reset-without-run",
    ],
)
def test_options_that_do_not_go_together_are_invalid_input(
    tmp_path, monkeypatch, capsys, argv, named
):
    monkeypatch.chdir(tmp_path)

    status = command.main(["fleet", *argv])

    assert status == 2
    assert named in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["status", "--router", "host:8000"],
        ["status", "--router", "http://user@host:8000"],
        ["drain", "d0", "--deadline", "86401"],
        ["drain", "--router", HOLDER],
        ["drain", "d0", "d1"],
    ],
    ids=[
        "router-without-scheme",
        "router-with-userinfo",
        "deadline-over-a-day",
        "no-engine",
        "two-engines",
    ],
)
def test_an_argument_error_exits_2_with_a_usage_message(capsys, argv):
    with pytest.raises(SystemExit) as exited:
        command.main(["fleet", *argv])

    assert exited.value.code == 2
    assert "usage:" in capsys.readouterr().err
