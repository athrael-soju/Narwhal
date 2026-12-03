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
    ("action", "options", "problem"),
    [
        pytest.param("status", {}, "--fleet: on SSH hosts", id="attach-ssh"),
        pytest.param("down", {"target": "kubernetes"}, "--namespace", id="attach-kubernetes"),
        pytest.param("plan", {}, "narwhal-fleet.yaml, which does not exist", id="no-fleet"),
    ],
)
def test_environment_refuses_inputs_the_action_cannot_read(args, capsys, action, options, problem):
    assert action_env.environment(args(action, **options), {}) is None
    assert problem in capsys.readouterr().err


@pytest.mark.parametrize(
    "text",
    ["plain: text\n", "NARWHAL_TTFT_S=1\nNARWHAL_GPU_IDS=0,1\n"],
    ids=["mapping", "name-value-lines"],
)
def test_environment_refuses_a_file_that_is_not_a_fleet_document(args, tmp_path, capsys, text):
    (tmp_path / "fleet.yaml").write_text(text)

    assert action_env.environment(args("plan", fleet=tmp_path / "fleet.yaml"), {}) is None
    err = capsys.readouterr().err
    assert "is not a NarwhalFleet document" in err
    assert "write one with narwhal deploy init" in err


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
