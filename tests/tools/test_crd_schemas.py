"""Tests for the JSON schemas of the pinned Prometheus Operator and Gateway CRD bundles."""

from __future__ import annotations

import hashlib
import json
import re

import pytest

from tools.maintenance import gateway_crds, operator_schemas
from tools.maintenance.operator_schemas import schemas, strict

BUNDLE = b"""\
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
spec:
  group: monitoring.example.com
  names: {kind: ServiceMonitor}
  versions:
  - name: v1
    schema:
      openAPIV3Schema:
        type: object
        properties:
          spec:
            type: object
            properties:
              op: {type: string, enum: [=, "!="]}
  - name: v0
    served: false
    schema: {openAPIV3Schema: {type: object}}
---
apiVersion: v1
kind: ConfigMap
---
"""
SCHEMA = "monitoring.example.com/servicemonitor_v1.json"


@pytest.fixture
def operator(monkeypatch, web):
    """Fake web that serves the pinned Prometheus Operator CRD bundle."""
    monkeypatch.setattr(operator_schemas, "URL", "https://example.com/crds.yaml")
    monkeypatch.setattr(operator_schemas, "SHA256", hashlib.sha256(BUNDLE).hexdigest())
    web.serve("https://example.com/crds.yaml", BUNDLE)
    return web


def test_strict_closes_each_object_that_lists_its_properties():
    schema = {
        "type": "object",
        "properties": {
            "open": {
                "type": "object",
                "x-kubernetes-preserve-unknown-fields": True,
                "properties": {},
            },
            "map": {"type": "object", "properties": {}, "additionalProperties": {"type": "string"}},
            "items": {"type": "array", "items": {"anyOf": [{"properties": {}}]}},
        },
    }

    found = strict(schema)

    assert found["additionalProperties"] is False
    assert "additionalProperties" not in found["properties"]["open"]
    assert found["properties"]["map"]["additionalProperties"] == {"type": "string"}
    assert found["properties"]["items"]["items"]["anyOf"][0]["additionalProperties"] is False


def test_schemas_names_each_served_crd_version_by_group_kind_and_version():
    documents = [
        None,
        {"kind": "ConfigMap"},
        {
            "kind": "CustomResourceDefinition",
            "spec": {
                "group": "g.example.com",
                "names": {"kind": "Pool"},
                "versions": [
                    {"name": "v1", "schema": {"openAPIV3Schema": {"type": "object"}}},
                    {"name": "v2", "served": False},
                ],
            },
        },
    ]

    assert schemas(documents) == {"g.example.com/pool_v1.json": {"type": "object"}}


def test_install_writes_the_schemas_and_keeps_the_bundle(operator, tmp_path):
    written = operator_schemas.install(tmp_path)

    assert written == [tmp_path / SCHEMA]
    schema = json.loads(written[0].read_text())
    assert schema["additionalProperties"] is False
    assert schema["properties"]["spec"]["properties"]["op"]["enum"] == ["=", "!="]
    assert (tmp_path / operator_schemas.BUNDLE).read_bytes() == BUNDLE


def test_install_reads_a_kept_bundle_without_a_download(operator, tmp_path):
    (tmp_path / operator_schemas.BUNDLE).write_bytes(BUNDLE)

    operator_schemas.install(tmp_path)

    assert operator.requested == []
    assert (tmp_path / SCHEMA).is_file()


def test_install_downloads_again_over_a_kept_bundle_that_differs(operator, tmp_path):
    (tmp_path / operator_schemas.BUNDLE).write_bytes(b"stale")

    operator_schemas.install(tmp_path)

    assert operator.requested == ["https://example.com/crds.yaml"]
    assert (tmp_path / operator_schemas.BUNDLE).read_bytes() == BUNDLE


def test_install_refuses_a_download_that_differs_from_its_pin(operator, tmp_path):
    operator.serve("https://example.com/crds.yaml", BUNDLE + b"# changed\n")

    with pytest.raises(SystemExit, match=r"example\.com/crds\.yaml"):
        operator_schemas.install(tmp_path)

    assert list(tmp_path.iterdir()) == []


def test_operator_main_reports_the_schema_count(operator, argv, tmp_path, capsys):
    argv(str(tmp_path))

    operator_schemas.main()

    assert "wrote 1 Prometheus Operator" in capsys.readouterr().out


@pytest.fixture
def gateway(monkeypatch, web):
    """Fake web that serves two pinned Gateway CRD bundles."""
    second = BUNDLE.replace(b"ServiceMonitor", b"InferencePool")
    bundles = {}
    for name, data in (("a.yaml", BUNDLE), ("b.yaml", second)):
        bundles[name] = (f"https://example.com/{name}", hashlib.sha256(data).hexdigest())
        web.serve(f"https://example.com/{name}", data)
    monkeypatch.setattr(gateway_crds, "BUNDLES", bundles)
    return web


def test_gateway_install_keeps_every_bundle_and_writes_their_schemas(gateway, tmp_path):
    paths = gateway_crds.install(tmp_path)

    assert paths == [tmp_path / "a.yaml", tmp_path / "b.yaml"]
    assert (tmp_path / SCHEMA).is_file()
    assert (tmp_path / "monitoring.example.com/inferencepool_v1.json").is_file()


def test_gateway_install_reads_kept_bundles_without_a_download(gateway, tmp_path):
    gateway_crds.install(tmp_path)
    gateway.requested.clear()

    gateway_crds.install(tmp_path)

    assert gateway.requested == []


def test_gateway_install_refuses_a_download_that_differs_from_its_pin(gateway, tmp_path):
    gateway.serve("https://example.com/b.yaml", b"changed")

    with pytest.raises(SystemExit, match=r"example\.com/b\.yaml"):
        gateway_crds.install(tmp_path)


def test_gateway_main_names_both_pinned_versions(gateway, argv, tmp_path, capsys):
    argv(str(tmp_path))

    gateway_crds.main()

    out = capsys.readouterr().out
    assert gateway_crds.GATEWAY_API_VERSION in out
    assert gateway_crds.INFERENCE_EXTENSION_VERSION in out


def test_every_downloaded_crd_bundle_has_a_sha256_pin():
    pins = [(operator_schemas.URL, operator_schemas.SHA256), *gateway_crds.BUNDLES.values()]

    assert len(pins) == 3
    for url, digest in pins:
        assert url.startswith("https://"), url
        assert re.fullmatch(r"[0-9a-f]{64}", digest), url
