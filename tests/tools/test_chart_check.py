"""Test the lint, render and validate steps behind `make chart-check`."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from tools.maintenance import chart_check

MANIFEST = "kind: ConfigMap\n"
# Each stand-in appends its arguments to calls.log. `helm template` prints MANIFEST.
# A stand-in exits 1 when the file named after its first argument exists.
STAND_IN = """#!/bin/sh
here=$(dirname "$0")
echo "$(basename "$0") $*" >> "$here/calls.log"
if [ -e "$here/fail-$(basename "$0")-$1" ]; then echo "refused by $1" >&2; exit 1; fi
if [ "$1" = template ]; then printf 'kind: ConfigMap\\n'; fi
"""


@pytest.fixture
def tools(tmp_path: Path) -> Path:
    """Install stand-ins for helm and kubeconform, and return their directory."""
    directory = tmp_path / "bin"
    directory.mkdir()
    for name in ("helm", "kubeconform"):
        (directory / name).write_text(STAND_IN)
        os.chmod(directory / name, 0o755)
    return directory


@pytest.fixture
def check(tools, argv, tmp_path):
    """Run `main()` on a chart directory with the stand-ins, and return the output directory."""

    def run() -> Path:
        argv(
            *("--chart", str(tmp_path / "chart"), "--schemas", str(tmp_path / "schemas")),
            *("--out", str(tmp_path / "out"), "--kube-version", "1.35.0"),
            *("--helm", str(tools / "helm"), "--kubeconform", str(tools / "kubeconform")),
        )
        chart_check.main()
        return tmp_path / "out"

    return run


PINNED_SCHEMAS = re.compile(
    r"^https://raw\.githubusercontent\.com/yannh/kubernetes-json-schema/[0-9a-f]{40}/"
)


def calls(tools: Path) -> list[list[str]]:
    return [line.split() for line in (tools / "calls.log").read_text().splitlines()]


def unpinned_schema_locations(validate: list[str], schemas: Path) -> list[str]:
    """Schema locations of a kubeconform call that are neither a pinned commit nor `schemas`."""
    locations = [
        validate[index + 1] for index, arg in enumerate(validate) if arg == "-schema-location"
    ]
    return [
        location
        for location in locations
        if not location.startswith(f"{schemas}/") and not PINNED_SCHEMAS.match(location)
    ]


def test_main_lints_renders_and_validates_each_release(check, tools, tmp_path, capsys):
    out = check()

    for name, build in chart_check.RELEASES.items():
        assert json.loads((out / f"{name}.json").read_text()) == build()
        assert (out / f"{name}.manifests.yaml").read_text() == MANIFEST
    ran = calls(tools)
    assert [call[:2] for call in ran] == [
        ["helm", "lint"],
        ["helm", "template"],
        ["kubeconform", "-strict"],
    ] * len(chart_check.RELEASES)
    lint, template, validate = ran[:3]
    values = str(out / "defaults.json")
    assert lint[2:] == ["--strict", str(tmp_path / "chart"), "--namespace", "example", "-f", values]
    assert template[-6:] == ["--kube-version", "1.35.0", "--namespace", "example", "-f", values]
    assert validate[-1] == str(out / "defaults.manifests.yaml")
    location = f"{tmp_path / 'schemas'}/{{{{.Group}}}}/{{{{.ResourceKind}}}}"
    assert location + "_{{.ResourceAPIVersion}}.json" in validate
    assert capsys.readouterr().out.splitlines() == [
        f"{name}: linted, rendered and validated" for name in chart_check.RELEASES
    ]


@pytest.mark.parametrize(
    ("failing", "ran"),
    [
        ("helm-lint", [["helm", "lint"]]),
        ("helm-template", [["helm", "lint"], ["helm", "template"]]),
        (
            "kubeconform--strict",
            [["helm", "lint"], ["helm", "template"], ["kubeconform", "-strict"]],
        ),
    ],
    ids=["lint", "template", "kubeconform"],
)
def test_main_exits_1_at_the_first_command_that_fails(check, tools, capsys, failing, ran):
    (tools / f"fail-{failing}").touch()

    with pytest.raises(SystemExit) as raised:
        check()

    assert raised.value.code == 1
    assert [call[:2] for call in calls(tools)] == ran
    assert f"refused by {ran[-1][1]}" in capsys.readouterr().err


def test_releases_cover_each_monitoring_and_gateway_mode_and_direct_engines():
    built = {name: build() for name, build in chart_check.RELEASES.items()}

    assert set(built["defaults"]) == {"images"}
    assert "prometheus" in built["values"]["monitoring"]
    assert built["cluster-values"]["monitoring"]["serviceMonitors"]["enabled"] is True
    assert built["direct-values"]["directEngines"]["count"] == 2
    assert built["route-values"]["gateway"]["mode"] == "httpRoute"
    assert built["pool-values"]["gateway"]["mode"] == "inferencePool"


def pod(env: list[dict]) -> str:
    """Rendered Deployment whose one container has the given environment."""
    container = {"name": "app", "image": "i", "env": env}
    document = {"kind": "Deployment", "spec": {"template": {"spec": {"containers": [container]}}}}
    return "---\n" + json.dumps(document) + "\n"


@pytest.mark.parametrize(
    ("env", "found"),
    [
        ([{"name": "NARWHAL_ROUTER_TOKEN", "value": "t"}], ["app: NARWHAL_ROUTER_TOKEN"]),
        (
            [{"name": "KEY", "valueFrom": {"secretKeyRef": {"name": "narwhal-engine-key"}}}],
            ["app: KEY"],
        ),
        (
            [{"name": "GF_SECURITY_ADMIN_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "g"}}}],
            [],
        ),
        ([{"name": "VLLM_API_KEY", "value": "k"}], ["app: VLLM_API_KEY"]),
        ([{"name": "NARWHAL_ATTESTATION_KEY", "value": "k"}], ["app: NARWHAL_ATTESTATION_KEY"]),
    ],
    ids=["token-value", "engine-key-secret", "other-secret", "backend-key", "attestation-key"],
)
def test_credential_variables_name_each_container_that_reads_a_fleet_credential(env, found):
    assert chart_check.credential_variables(pod(env)) == found


def test_credential_variables_find_the_secrets_a_fleet_names_and_env_from_sources():
    fleet = {
        "kind": "NarwhalFleet",
        "spec": {"engines": {"apiKeySecret": {"name": "own-key", "key": "k"}}},
    }
    container = {
        "name": "app",
        "envFrom": [{"secretRef": {"name": "narwhal-router-token"}}, {"secretRef": {"name": "g"}}],
        "env": [{"name": "KEY", "valueFrom": {"secretKeyRef": {"name": "own-key"}}}],
    }
    pod_document = {"kind": "Pod", "spec": {"containers": [container]}}
    manifests = "---\n" + json.dumps(fleet) + "\n---\n" + json.dumps(pod_document) + "\n"

    assert chart_check.credential_variables(manifests) == [
        "app: envFrom narwhal-router-token",
        "app: KEY",
    ]


def test_main_exits_1_when_a_rendered_container_reads_a_fleet_credential(
    check, tools, monkeypatch, capsys
):
    rendered = pod([{"name": "NARWHAL_ENGINE_KEY", "value": "k"}])
    monkeypatch.setattr(chart_check, "run", lambda command: rendered)

    with pytest.raises(SystemExit) as raised:
        check()

    assert raised.value.code == 1
    assert "app: NARWHAL_ENGINE_KEY" in capsys.readouterr().err


def test_each_schema_location_is_the_local_crd_schemas_or_a_pinned_commit(check, tools, tmp_path):
    check()

    validations = [call for call in calls(tools) if call[0] == "kubeconform"]
    assert len(validations) == len(chart_check.RELEASES)
    for validate in validations:
        assert validate.count("-schema-location") == 2
        assert unpinned_schema_locations(validate, tmp_path / "schemas") == []


@pytest.mark.parametrize(
    "location",
    [
        "default",
        "https://raw.githubusercontent.com/yannh/kubernetes-json-schema/master/x.json",
        "https://example.com/schemas/{{.ResourceKind}}.json",
    ],
    ids=["default", "branch", "other-host"],
)
def test_the_schema_check_refuses_an_unpinned_location(
    check, tools, tmp_path, monkeypatch, location
):
    monkeypatch.setattr(chart_check, "KUBERNETES_SCHEMAS", location)

    check()

    validate = next(call for call in calls(tools) if call[0] == "kubeconform")
    assert unpinned_schema_locations(validate, tmp_path / "schemas") == [location]
