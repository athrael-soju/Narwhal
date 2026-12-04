"""Tests for the credential files that a container's command loads into its environment."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from narwhal.deployment import credential_files

SHOW = "import json, os; print(json.dumps({k: v for k, v in os.environ.items() if 'KEY' in k}))"


def start(directory, required=()) -> subprocess.CompletedProcess:
    """Process started through the loader, with a test directory as the credential mount."""
    loader = credential_files.prefix(required)
    argv = [*loader[:3], str(directory), loader[4], sys.executable, "-c", SHOW]
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def loaded(directory, required=()) -> tuple[int, dict]:
    """Exit status and credential variables of a process started through the loader."""
    result = start(directory, required)
    return result.returncode, json.loads(result.stdout or "{}")


def test_the_loader_sets_each_file_as_a_variable_with_its_exact_value(tmp_path):
    (tmp_path / "ENGINE_KEY").write_text("k$y 'q'\n\n")
    (tmp_path / "OTHER_KEY").write_text("v")

    assert loaded(tmp_path) == (0, {"ENGINE_KEY": "k$y 'q'\n\n", "OTHER_KEY": "v"})


def test_the_loader_skips_names_that_are_no_variable_and_entries_that_are_no_file(tmp_path):
    (tmp_path / "ENGINE_KEY.draft").write_text("x")
    (tmp_path / "..data").mkdir()
    (tmp_path / "DIR_KEY").mkdir()
    (tmp_path / "GONE_KEY").symlink_to(tmp_path / "missing")

    assert loaded(tmp_path) == (0, {})


def test_the_loader_allows_a_missing_directory_without_required_credentials(tmp_path):
    assert loaded(tmp_path / "absent") == (0, {})


def test_the_loader_accepts_non_empty_required_credential_files(tmp_path):
    (tmp_path / "ENGINE_KEY").write_text("k")
    (tmp_path / "OTHER_KEY").write_text("v")

    assert loaded(tmp_path, ["OTHER_KEY", "ENGINE_KEY"]) == (
        0,
        {"ENGINE_KEY": "k", "OTHER_KEY": "v"},
    )


@pytest.mark.parametrize("state", ["no directory", "empty directory", "empty file", "other file"])
def test_the_loader_rejects_a_missing_or_empty_required_credential_file(tmp_path, state):
    directory = tmp_path / "mount"
    if state != "no directory":
        directory.mkdir()
    if state == "empty file":
        (directory / "ENGINE_KEY").write_text("")
    if state == "other file":
        (directory / "ENGINE_KEY_OLD").write_text("k")

    result = start(directory, ["ENGINE_KEY"])

    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == f"credential file {directory}/ENGINE_KEY is missing or empty\n"


def test_the_prefix_refuses_an_invalid_credential_variable_name():
    with pytest.raises(ValueError, match="'A:B'"):
        credential_files.prefix(["A:B"])


def test_the_command_passes_the_mount_the_required_names_and_the_arguments_after_the_loader():
    assert credential_files.command(["narwhal-serve", "--port", "8000"], ["B_KEY", "A_KEY"]) == [
        "/bin/sh",
        "-c",
        credential_files.LOADER,
        credential_files.MOUNT,
        "A_KEY:B_KEY",
        "narwhal-serve",
        "--port",
        "8000",
    ]


def test_a_secret_volume_names_each_file_after_its_variable_and_mounts_read_only():
    volume = credential_files.secret_volume("creds", [("NARWHAL_ENGINE_KEY", "engine", "key")])

    assert volume == {
        "name": "creds",
        "projected": {
            "defaultMode": 0o444,
            "sources": [
                {
                    "secret": {
                        "name": "engine",
                        "items": [{"key": "key", "path": "NARWHAL_ENGINE_KEY"}],
                    }
                }
            ],
        },
    }
    assert credential_files.mount("creds") == {
        "name": "creds",
        "mountPath": "/narwhal-credentials",
        "readOnly": True,
    }
