"""Test the controller settings and the state volume's NFS exports."""

from __future__ import annotations

import json
import os
import re

import pytest

from narwhal.deployment.kubernetes import rollout
from narwhal.deployment.kubernetes.controller.settings import (
    KEY_CHECK_SECONDS,
    Settings,
    read_state_exports,
)

GRAFANA = {
    "secretName": "grafana-admin",
    "userKey": "user",
    "passwordKey": "password",
    "owner": "grafana",
}


def test_of_reads_the_chart_values(settings_values):
    settings = Settings.of({**settings_values, "grafanaAdmin": GRAFANA})

    assert settings.admission_policy == "narwhal-narwhal"
    assert settings.secret_policy == "narwhal-narwhal-secrets"
    assert (settings.user, settings.group, settings.fleet) == (10002, 10002, "fleet")
    assert settings.key_check_period == KEY_CHECK_SECONDS
    assert settings.grafana_admin == GRAFANA


@pytest.mark.parametrize(
    ("name", "value"),
    [
        pytest.param("stateClaim", "Not_A_Name", id="state-claim"),
        pytest.param("engineServiceAccount", None, id="engine-account"),
        pytest.param("admissionPolicy", 7, id="admission-policy"),
        pytest.param("runtimeClassNames", "gvisor", id="runtime-classes"),
        pytest.param("modelHostPathPrefixes", [1], id="host-path-prefixes"),
        pytest.param("keyCheckPeriodSeconds", 0, id="key-check-zero"),
        pytest.param("keyCheckPeriodSeconds", True, id="key-check-bool"),
        pytest.param("keyCheckPeriodSeconds", float("inf"), id="key-check-infinite"),
        pytest.param("image", "registry.example.com/narwhal:latest", id="image-tag"),
        pytest.param("hostImage", "host:1", id="host-image"),
        pytest.param("haproxyImage", 3, id="haproxy-image"),
        pytest.param("engineImages", {"vllm": "engine:1"}, id="engine-images"),
        pytest.param("releaseManifest", {}, id="release-manifest"),
        pytest.param("runAsUser", -1, id="run-as-user"),
        pytest.param("runAsGroup", True, id="run-as-group"),
        pytest.param("fleet", 1, id="fleet"),
        pytest.param("grafanaAdmin", {**GRAFANA, "passwordKey": "user"}, id="grafana-same-keys"),
        pytest.param("grafanaAdmin", {"secretName": "grafana-admin"}, id="grafana-fields"),
    ],
)
def test_of_rejects_a_bad_value(settings_values, name, value):
    with pytest.raises(ValueError, match=name):
        Settings.of({**settings_values, name: value})


def test_of_names_every_problem(settings_values):
    with pytest.raises(ValueError, match=r"stateClaim.*image must"):
        Settings.of({**settings_values, "stateClaim": "", "image": ""})


def test_of_accepts_an_unreadable_release_manifest(settings_values):
    settings = Settings.of({**settings_values, "releaseManifest": "{"})

    assert settings.values["releaseManifest"] == "{"


def test_load_reads_a_settings_file(tmp_path, settings_values):
    path = tmp_path / "controller.json"
    path.write_text(json.dumps(settings_values))

    assert Settings.load(path).image == settings_values["image"]


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        pytest.param(None, "cannot read", id="missing"),
        pytest.param("{", "cannot read", id="malformed"),
        pytest.param("[]", "one JSON object", id="list"),
    ],
)
def test_load_rejects_an_unusable_file(tmp_path, content, problem):
    path = tmp_path / "controller.json"
    if content is not None:
        path.write_text(content)

    with pytest.raises(ValueError, match=problem):
        Settings.load(path)


def test_backed_by_refuses_a_model_volume_on_the_state_export(settings_values, fleet):
    nfs = {
        "modelVolumeSources": ["nfs"],
        "modelNfsServers": ["nfs.example.com"],
        "modelNfsPathPrefixes": ["/exports"],
    }
    settings = Settings.of({**settings_values, **nfs})
    fleet["spec"]["engines"]["modelVolume"] = {
        "nfs": {"server": "nfs.example.com", "path": "/exports/state/models"}
    }
    rollout.settings_env(fleet, settings.values)

    backed = settings.backed_by([("nfs.example.com", "/exports/state")])

    with pytest.raises(ValueError, match=re.escape("nfs.example.com:/exports/state/models")):
        rollout.settings_env(fleet, backed.values)


def test_read_state_exports_reads_the_nfs_export_of_the_state_mount(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        f"36 25 0:45 / {os.path.realpath(state)} rw shared:1 - nfs4 "
        "nfs.example.com:/exports/state rw,addr=10.0.0.5\n"
    )

    assert read_state_exports(state, mountinfo) == (
        ("10.0.0.5", "/exports/state"),
        ("nfs.example.com", "/exports/state"),
    )


@pytest.mark.parametrize(
    "mountinfo",
    [
        pytest.param(None, id="unreadable"),
        pytest.param("36 25 8:1 / /state rw - ext4 /dev/sda1 rw\n", id="local-disk"),
    ],
)
def test_read_state_exports_finds_no_export(tmp_path, mountinfo):
    path = tmp_path / "mountinfo"
    if mountinfo is not None:
        path.write_text(mountinfo)

    assert read_state_exports(tmp_path / "state", path) == ()
