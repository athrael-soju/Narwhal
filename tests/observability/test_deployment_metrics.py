"""Tests for the deployment status document and its metrics."""

from __future__ import annotations

import json

import pytest

from narwhal.observability.metrics.deployment import read_status, render_deployment
from narwhal.observability.metrics.families import values


@pytest.fixture
def status() -> dict:
    """Deployment status with valid and invalid timestamps, two stages and two engines."""
    return {
        "schema": "narwhal.deployment-status",
        "schema_version": 1,
        "fleet": "f",
        "target": "ssh",
        "run_id": "run-2",
        "updated_at": 1700000100,
        "last_passed_at": 1700000000.5,
        "qualified_at": None,
        "profiled_at": True,
        "calibrated_at": float("inf"),
        "stages": [
            {"stage": "profile", "instance": "fleet", "state": "passed", "reused_from": "run-1"},
            {"stage": "trial", "instance": "fleet", "state": "failed"},
        ],
        "fabric": [{"edge": "h0->h1", "measured_gbps": 90.0, "budget_gbps": 40.0}],
        "engines": [
            {"iid": "e0", "generation": "sha256:ab", "attested_at": 1700000050},
            {"iid": "e1", "generation": "sha256:cd", "attested_at": None},
        ],
        "engine_nodes": [
            {"iid": "e0", "node": "n0", "ready": True},
            {"iid": "e1", "node": "n1", "ready": False},
            {"iid": "e2", "node": "n2", "ready": "yes"},
            "not-a-row",
        ],
    }


def test_read_status_returns_a_valid_document(tmp_path, status):
    path = tmp_path / "deployment-status.json"
    path.write_text(json.dumps(status))

    assert read_status(path)["run_id"] == "run-2"


@pytest.mark.parametrize(
    "content",
    [None, "{not json", '{"schema": "narwhal.other", "schema_version": 1}', "[]"],
    ids=["missing", "malformed", "other-schema", "not-an-object"],
)
def test_read_status_returns_none_for_a_missing_or_invalid_document(tmp_path, content):
    path = tmp_path / "deployment-status.json"
    if content is not None:
        path.write_text(content)

    assert read_status(path) is None


def test_render_deployment_exports_the_run_stages_fabric_and_engines(status):
    samples = [s for family in render_deployment(status) for s in family.samples]

    assert values(samples, "narwhal_deployment_info", {"run_id": "run-2", "target": "ssh"}) == [1]
    failed = {"stage": "trial", "stage_instance": "fleet", "state": "failed"}
    assert values(samples, "narwhal_deployment_stage_state", failed) == [1]
    reused = {"stage": "profile", "source_run_id": "run-1"}
    assert values(samples, "narwhal_deployment_stage_reused_info") == [1]
    assert values(samples, "narwhal_deployment_stage_reused_info", reused) == [1]
    assert values(samples, "narwhal_fabric_edge_measured_gbps", {"edge": "h0->h1"}) == [90.0]
    assert values(samples, "narwhal_fabric_edge_budget_gbps", {"edge": "h0->h1"}) == [40.0]
    generation = {"iid": "e1", "generation": "sha256:cd"}
    assert values(samples, "narwhal_engine_attestation_generation_info", generation) == [1]
    assert values(samples, "narwhal_deployment_engine_node_ready", {"node": "n0"}) == [1]
    assert values(samples, "narwhal_deployment_engine_node_ready", {"node": "n1"}) == [0]
    assert len(values(samples, "narwhal_deployment_engine_node_ready")) == 2


def test_only_finite_numeric_times_render_as_timestamps(status):
    samples = [s for family in render_deployment(status) for s in family.samples]

    assert values(samples, "narwhal_deployment_updated_timestamp_seconds") == [1700000100]
    assert values(samples, "narwhal_deployment_last_passed_timestamp_seconds") == [1700000000.5]
    for name in ("qualified", "profiled", "calibrated"):
        assert values(samples, f"narwhal_deployment_{name}_timestamp_seconds") == []
    assert values(samples, "narwhal_engine_attested_timestamp_seconds") == [1700000050]
