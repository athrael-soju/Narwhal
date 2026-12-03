"""Tests for the verification and reuse of recorded stage outputs."""

from __future__ import annotations

import hashlib
import os

import pytest

from narwhal.deployment.pipeline import run_record
from narwhal.deployment.provision.reuse import (
    Evidence,
    Source,
    Unverified,
    host_fingerprint,
    read_output,
    verified,
    write,
)

ATTEMPT = "stages/images/attempt-1"


@pytest.fixture
def recorded(tmp_path):
    """Salt and stage entry of one recorded output in the test directory."""
    salt = run_record.salt(tmp_path)
    path = tmp_path / ATTEMPT / "images.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"{}\n")
    path.chmod(0o600)
    output = {
        "path": f"{ATTEMPT}/images.json",
        "size": 3,
        "mode": "0600",
        "hmac_sha256": run_record.keyed(salt, "sha256:" + hashlib.sha256(b"{}\n").hexdigest()),
    }
    return salt, {"directory": ATTEMPT, "outputs": [output]}


def test_read_output_returns_the_verified_bytes_of_a_recorded_file(tmp_path, recorded):
    salt, entry = recorded

    assert read_output(tmp_path, salt, entry, "images.json") == b"{}\n"


@pytest.mark.parametrize(
    ("damage", "match"),
    [
        pytest.param(lambda path: path.write_bytes(b"[]\n"), "changed$", id="content"),
        pytest.param(lambda path: path.chmod(0o644), "changed size or mode", id="mode"),
        pytest.param(lambda path: path.unlink(), "cannot be read", id="missing"),
        pytest.param(
            lambda path: (path.unlink(), os.symlink("/etc/hostname", path)),
            "cannot be read",
            id="symbolic-link",
        ),
    ],
)
def test_verified_refuses_a_file_that_differs_from_its_record(tmp_path, recorded, damage, match):
    salt, entry = recorded
    damage(tmp_path / ATTEMPT / "images.json")

    with pytest.raises(Unverified, match=match):
        verified(tmp_path, salt, entry["outputs"][0])


def test_verified_refuses_a_path_outside_the_run_directory(tmp_path, recorded):
    salt, entry = recorded

    with pytest.raises(Unverified, match="lies outside"):
        verified(tmp_path, salt, entry["outputs"][0] | {"path": "../images.json"})


def test_read_output_refuses_a_file_the_entry_does_not_record(tmp_path, recorded):
    salt, entry = recorded

    with pytest.raises(Unverified, match=f"{ATTEMPT}/other.json is not a recorded output"):
        read_output(tmp_path, salt, entry, "other.json")


def test_write_copies_each_file_at_its_recorded_mode(tmp_path):
    files = [Evidence("images.json", b"{}", 0o600), Evidence("logs/pull.log", b"ok", 0o640)]

    write(tmp_path / "copy", files)

    assert (tmp_path / "copy/logs/pull.log").read_bytes() == b"ok"
    assert (tmp_path / "copy/logs/pull.log").stat().st_mode & 0o777 == 0o640


def test_write_refuses_a_path_outside_the_attempt_and_an_existing_attempt(tmp_path):
    with pytest.raises(Unverified, match="lies outside"):
        write(tmp_path / "copy", [Evidence("../x", b"", 0o600)])
    (tmp_path / "copy").mkdir()
    with pytest.raises(FileExistsError):
        write(tmp_path / "copy", [])


def write_record(directory, entry, **changes):
    """Write an ssh run record with one images stage."""
    lists = ("live_outputs", "processes", "jobs", "stale_jobs", "reasons")
    stage = {name: [] for name in lists}
    stage |= {"products": {}, "observed_at": {}, "job_uids": {}, "input_digests": {}}
    stage |= dict.fromkeys(("command", "failure", "invalidation", "reused"), None)
    stage |= {"stage": "images", "scope": "host", "instance": "node-1", "status": "passed"}
    stage |= {"attempt": 1, "definition": "sha256:" + "0" * 64, "started_at": 0, "ended_at": 1}
    run_record.write(
        directory,
        {
            "run_id": "a" * 32,
            "target": "ssh",
            "narwhal_version": "1.0.0",
            "revision": "r1",
            "graph_sha256": "sha256:" + "0" * 64,
            "created_at": 0,
            "updated_at": 1,
            "lock": None,
            "stale_locks": [],
            "inputs": {},
            "until": None,
            "stages": {"images[node-1]": stage | dict(entry) | changes},
        },
    )


def test_source_reads_the_verified_evidence_of_a_passed_stage(tmp_path, recorded):
    write_record(tmp_path, recorded[1])

    source = Source(tmp_path, "ssh")

    assert source.read("images[node-1]", "images.json") == b"{}\n"
    assert source.evidence(source.entry("images[node-1]")) == (
        Evidence("images.json", b"{}\n", 0o600),
    )


def test_source_refuses_a_stage_that_has_not_passed(tmp_path, recorded):
    write_record(tmp_path, recorded[1], status="invalidated", invalidation="inputs changed")

    with pytest.raises(Unverified, match=r"images\[node-1\] has not passed in run a{32}"):
        Source(tmp_path, "ssh").read("images[node-1]", "images.json")


def test_source_refuses_a_directory_without_a_run_record_of_its_target(tmp_path, recorded):
    with pytest.raises(ValueError, match="holds no run record"):
        Source(tmp_path, "ssh")
    write_record(tmp_path, recorded[1])
    with pytest.raises(ValueError, match="holds a ssh run, not a kubernetes run"):
        Source(tmp_path, "kubernetes")


def test_host_fingerprint_keeps_the_identity_of_the_host_and_its_interfaces():
    observed = {
        "hostname": "gpu-a",
        "runtime": "cuda",
        "drivers": {"gpu_driver": "570"},
        "interfaces": [
            {
                "ifname": "eth1",
                "mtu": 9000,
                "addr_info": [{"family": "inet", "local": "10.0.0.1", "prefixlen": 24}],
            }
        ],
        "packages": {"vllm": "0.11.0"},
    }

    fingerprint = host_fingerprint(observed)

    assert (fingerprint["gpu_driver"], fingerprint["hca_firmware"]) == ("570", None)
    assert fingerprint["interfaces"][0]["addresses"] == ["inet 10.0.0.1/24"]
    assert "packages" not in fingerprint
