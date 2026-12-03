"""Test the `narwhal` root command."""

from __future__ import annotations

import importlib
import json

import pytest

from narwhal import command, provenance


@pytest.fixture(scope="module", autouse=True)
def subcommand_packages() -> None:
    """Import the packages of the `narwhal` subcommands."""
    for name in ("config.cli", "deployment.cli", "dev.cli", "diagnostics.bundle", "fleet.cli"):
        importlib.import_module(f"narwhal.{name}")


def test_version_prints_the_installed_distribution_version(capsys):
    with pytest.raises(SystemExit) as excinfo:
        command.main(["--version"])

    assert excinfo.value.code == 0
    expected = provenance.installed_version() + provenance.install_commit()
    assert capsys.readouterr().out == f"narwhal-inference {expected}\n"


def test_version_without_distribution_metadata_reports_it_unknown(no_distribution, capsys):
    with pytest.raises(SystemExit):
        command.main(["--version"])

    assert "unknown (distribution metadata unavailable)" in capsys.readouterr().out


def test_json_format_reports_a_missing_subcommand_as_invalid_arguments(capsys):
    status = command.main(["--format", "json"])

    result = json.loads(capsys.readouterr().out)
    assert (status, result["command"]) == (2, "narwhal")
    assert result["errors"][0]["code"] == "invalid_arguments"


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        (["diagnostics", "collect", "--router", "http://127.0.0.1:9", "--out", "{tmp}/a/b"], "a/b"),
        (["deploy", "status", "--run", "{tmp}/run"], "deploy status"),
        (["fleet", "status", "--run", "{tmp}/run"], "fleet status"),
        (["dev", "ask", "--run", "{tmp}/run", "hello"], "dev ask"),
        (["dev", "up"], "narwhal deploy run --target local"),
    ],
    ids=["diagnostics", "deploy", "fleet", "dev", "retired-dev"],
)
def test_each_subcommand_runs_in_the_package_that_owns_it(tmp_path, capsys, argv, named):
    status = command.main([part.replace("{tmp}", str(tmp_path)) for part in argv])

    assert status == 2
    assert named in capsys.readouterr().err
