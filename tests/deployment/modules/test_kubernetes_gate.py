"""Test the gate Job command that `kubernetes_gate` runs in an engine image."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile

import pytest

from narwhal.deployment import kubernetes_gate, remote


@pytest.fixture(autouse=True)
def kept_umask():
    """Restore the process umask that `main` changes."""
    found = os.umask(0o022)
    os.umask(found)
    yield
    os.umask(found)


def test_pack_gives_equal_bytes_for_equal_files_and_unpack_restores_them(tmp_path):
    files = {"plan/launch.json": b"{}", "run.sh": b"#!/bin/sh\n"}
    archive = tmp_path / "inputs.tar.gz"
    archive.write_bytes(kubernetes_gate.pack(files, {"run.sh": 0o700}))

    kubernetes_gate.unpack(archive, tmp_path / "into")

    assert (
        kubernetes_gate.pack(dict(reversed(files.items())), {"run.sh": 0o700})
        == archive.read_bytes()
    )
    assert (tmp_path / "into/plan/launch.json").read_bytes() == b"{}"
    assert (tmp_path / "into/run.sh").stat().st_mode & 0o777 == 0o700


def archive_with(tmp_path, info: tarfile.TarInfo):
    """Write an inputs archive holding the entry `info`."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as tar:
        tar.addfile(info, io.BytesIO(b"x" * info.size))
    path = tmp_path / "inputs.tar.gz"
    path.write_bytes(stream.getvalue())
    return path


def link(name: str) -> tarfile.TarInfo:
    """Symbolic link entry named `name`."""
    info = tarfile.TarInfo(name)
    info.type, info.linkname = tarfile.SYMTYPE, "/etc"
    return info


@pytest.mark.parametrize(
    "info",
    [tarfile.TarInfo("/abs"), tarfile.TarInfo("a/../../b"), link("ln")],
    ids=["absolute", "climbing", "link"],
)
def test_unpack_refuses_an_unsafe_entry(tmp_path, info):
    with pytest.raises(ValueError, match="unsafe entry"):
        kubernetes_gate.unpack(archive_with(tmp_path, info), tmp_path / "into")


def test_returned_finds_named_files_and_trees_and_skips_absent_ones(tmp_path):
    (tmp_path / "tree/sub").mkdir(parents=True)
    (tmp_path / "tree/sub/a.json").write_text("{}")
    (tmp_path / "one.txt").write_text("1")

    found = kubernetes_gate.returned(
        [
            f"one={tmp_path}/one.txt",
            f"out/={tmp_path}/tree",
            f"gone={tmp_path}/no",
            f"d/={tmp_path}/no",
        ]
    )

    assert found == {"one": tmp_path / "one.txt", "out/sub/a.json": tmp_path / "tree/sub/a.json"}


def test_main_runs_the_command_on_unpacked_inputs_and_prints_its_files(fp, tmp_path, capsys):
    archive = tmp_path / "inputs.tar.gz"
    archive.write_bytes(kubernetes_gate.pack({"in.txt": b"input"}))
    into, result = tmp_path / "work", tmp_path / "result.json"

    def write_result(process):
        result.write_text((into / "in.txt").read_text() + "-checked")

    fp.register(["gate-check", "--fast"], callback=write_result)

    status = kubernetes_gate.main(
        [
            "run",
            "--inputs",
            str(archive),
            "--into",
            str(into),
            "--return",
            f"result={result}",
            "--",
            "gate-check",
            "--fast",
        ]
    )

    out = capsys.readouterr().out
    manifest = json.loads(out.splitlines()[-1].removeprefix(kubernetes_gate.MANIFEST))
    assert status == 0
    assert remote.files(out) == {"result": b"input-checked"}
    assert manifest["result"]["sha256"] == hashlib.sha256(b"input-checked").hexdigest()


def test_main_returns_the_command_status_with_its_cause_and_keeps_the_files(
    fp, tmp_path, monkeypatch, capsys
):
    (tmp_path / "log.txt").write_text("trace")
    monkeypatch.setenv(kubernetes_gate.KEEP_ENV, str(tmp_path / "keep"))
    fp.register(["gate-check"], returncode=3)

    status = kubernetes_gate.main(["run", "--return", f"logs/log={tmp_path}/log.txt", "gate-check"])

    assert status == 3
    assert "narwhal-gate: gate-check exited with status 3" in capsys.readouterr().err
    assert (tmp_path / "keep/files/logs/log").read_text() == "trace"


def test_main_needs_a_command(capsys):
    with pytest.raises(SystemExit) as excinfo:
        kubernetes_gate.main(["run", "--"])

    assert excinfo.value.code == 2
    assert "name the command" in capsys.readouterr().err
