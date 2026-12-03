"""Test the variables read by a deploy action and the input refusals."""

from __future__ import annotations

import argparse

import pytest

from narwhal.deployment.kubernetes import cli as kubernetes_cli
from narwhal.deployment.kubernetes import cluster
from narwhal.deployment.pipeline import action_env


@pytest.fixture
def args(tmp_path, monkeypatch):
    """Builder for an action's parsed options, run from an empty directory."""
    monkeypatch.chdir(tmp_path)

    def build(action, **options):
        values = {"fleet": None, "namespace": None, "run": tmp_path, "config": tmp_path / "config"}
        return argparse.Namespace(action=action, **{**values, **options})

    return build


@pytest.mark.parametrize(
    ("action", "options", "environ", "problem"),
    [
        pytest.param("run", {}, {"NARWHAL_TTFT_S": "1"}, "no longer reads", id="retired"),
        pytest.param("status", {}, {}, "--fleet: on SSH hosts", id="attach-ssh"),
        pytest.param("down", {"target": "kubernetes"}, {}, "--namespace", id="attach-kubernetes"),
        pytest.param("plan", {}, {}, "narwhal-fleet.yaml, which does not exist", id="no-fleet"),
    ],
)
def test_environment_refuses_inputs_the_action_cannot_read(
    args, capsys, action, options, environ, problem
):
    assert action_env.environment(args(action, **options), environ) is None
    assert problem in capsys.readouterr().err


def test_environment_names_each_problem_of_the_fleet_file(args, tmp_path, capsys):
    (tmp_path / "fleet.yaml").write_text("plain: text\n")

    assert action_env.environment(args("plan", fleet=tmp_path / "fleet.yaml"), {}) is None
    assert "holds no" in capsys.readouterr().err


def test_environment_attaches_to_the_namespace_the_run_directory_follows(args, tmp_path):
    (tmp_path / kubernetes_cli.FLEET_FILE).write_text('{"namespace": "team-a"}')

    env = action_env.environment(args("status", target="kubernetes"), {"HOME": "/home/op"})

    assert env == {"HOME": "/home/op", cluster.NAMESPACE: "team-a"}


def test_environment_of_a_derived_action_names_the_generated_files(args, tmp_path):
    env = action_env.environment(args("cache-groups"), {"HOME": "/home/op"})

    assert env is not None
    assert env["HOME"] == "/home/op"
    assert env["NARWHAL_HOSTS"] == str(tmp_path / "config" / "hosts.local.json")


@pytest.mark.parametrize(
    ("text", "namespace"),
    [('{"namespace": "team-a"}', "team-a"), ('{"namespace": 3}', None), ("{", None), (None, None)],
)
def test_followed_namespace_reads_the_fleet_a_run_directory_follows(tmp_path, text, namespace):
    if text is not None:
        (tmp_path / kubernetes_cli.FLEET_FILE).write_text(text)

    assert action_env.followed_namespace(tmp_path) == namespace
