"""Tests for the inputs and permission checks of the host inspection."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from narwhal.deployment.launch_engine.cli import main
from narwhal.deployment.launch_engine.inspection import (
    EVIDENCE,
    attestation_address,
    can_read_write,
    has_acl,
    load_inputs,
    same_ids,
)


def test_load_inputs_build_the_plan_that_prepare_would(launch_inputs, tmp_path):
    env = launch_inputs(env_settings={"NARWHAL_FABRIC_INTERFACE": "eth0", "NARWHAL_RUN_DIR": "/r"})

    inputs = load_inputs(env, "container", tmp_path / "out")

    assert (inputs.node, inputs.backend, inputs.plan["role"]) == ("1", "container", "engine-1")
    assert inputs.values["UCX_TLS"] == "tcp,sm,self,cuda"
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    ("env_settings", "error", "cause"),
    [
        ({"NARWHAL_RUN_DIR": None}, KeyError, "NARWHAL_RUN_DIR"),
        ({"NARWHAL_FABRIC_INTERFACE": ""}, KeyError, "NARWHAL_FABRIC_INTERFACE"),
        ({"NARWHAL_NODE_1_IP": "node-1"}, ValueError, "node-1"),
        ({"NARWHAL_NODE_1_ATTESTATION_URL": None}, KeyError, "ATTESTATION_URL"),
        ({"NARWHAL_NODE_1_ATTESTATION_URL": "http://10.0.0.11"}, ValueError, "host and port"),
    ],
    ids=["run-dir", "fabric", "address", "no-attestation", "attestation-port"],
)
def test_load_inputs_refuse_missing_or_malformed_inputs(
    launch_inputs, tmp_path, env_settings, error, cause
):
    base = {"NARWHAL_FABRIC_INTERFACE": "eth0", "NARWHAL_RUN_DIR": "/r"}
    env = launch_inputs(env_settings={**base, **env_settings})

    with pytest.raises(error, match=cause):
        load_inputs(env, "container", tmp_path / "out")


def test_load_inputs_refuse_a_record_that_is_no_object(launch_inputs, tmp_path):
    env = launch_inputs()
    Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"]).write_text("[]")

    with pytest.raises(ValueError, match="expected a JSON object"):
        load_inputs(env, "native", tmp_path / "out")


def test_attestation_address_returns_the_sidecar_host_and_port():
    env = {"NARWHAL_NODE_2_ATTESTATION_URL": "http://[fd00::2]:8010/v1/attestation"}

    assert attestation_address(env, "2") == ("fd00::2", 8010)


def stat_of(mode, uid=1000, gid=100):
    """Stat result of a character device with the given mode and owner."""
    return os.stat_result((stat.S_IFCHR | mode, 0, 0, 1, uid, gid, 0, 0, 0, 0))


@pytest.mark.parametrize(
    ("mode", "uid", "gid", "groups", "expected"),
    [
        (0o600, 1000, 1, [], True),
        (0o060, 1000, 1, [], False),
        (0o060, 2000, 100, [], True),
        (0o060, 2000, 5, [100], True),
        (0o600, 2000, 5, [], False),
        (0o666, 2000, 5, [], True),
        (0o000, 0, 0, [], True),
    ],
    ids=["owner", "owner-without-bits", "group", "supplementary", "other-denied", "other", "root"],
)
def test_can_read_write_follows_the_owner_group_and_other_bits(mode, uid, gid, groups, expected):
    assert can_read_write(stat_of(mode), uid, gid, groups) is expected


def test_has_acl_is_false_for_a_file_with_mode_bits_alone(tmp_path):
    path = tmp_path / "device"
    path.touch()

    assert has_acl(str(path)) is False


def test_same_ids_accepts_the_mappings_of_this_user_namespace():
    own = {name: Path("/proc/self", name).read_text() for name in ("uid_map", "gid_map")}

    assert same_ids(own) == []


def test_same_ids_reports_another_user_namespace_and_an_unknown_mapping():
    problems = same_ids({"uid_map": "0 100000 65536\n"})

    assert len(problems) == 2
    assert "uid_map '0 100000 65536'" in problems[0]
    assert "gid_map is unknown" in problems[1]


def test_inspect_host_fails_with_status_2_for_unreadable_inputs(
    launch_inputs, environ, monkeypatch, tmp_path, capsys
):
    environ(launch_inputs(env_settings={"NARWHAL_FABRIC_INTERFACE": "eth0"}))
    monkeypatch.delenv("NARWHAL_RUN_DIR", raising=False)

    with pytest.raises(SystemExit) as exit_:
        main(["inspect-host", "--out", str(tmp_path / "out")])

    assert exit_.value.code == 2
    assert "NARWHAL_RUN_DIR is unset" in capsys.readouterr().err


def test_inspect_host_refuses_an_evidence_directory_with_earlier_evidence(tmp_path, capsys):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / EVIDENCE).write_text("{}")

    status = main(["inspect-host", "--out", str(tmp_path / "out"), "--format", "json"])

    result = json.loads(capsys.readouterr().out)
    assert (status, result["errors"][0]["code"]) == (2, "output_exists")
