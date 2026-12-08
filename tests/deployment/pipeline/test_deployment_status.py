"""Tests for the deployment status document built from a run record."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment.pipeline import deployment_status
from narwhal.deployment.pipeline.deploy_graph import DEPLOY_GRAPH
from narwhal.deployment.pipeline.run_record import LEFT_FLEET

ORDER = DEPLOY_GRAPH.order()


def entry(stage, instance="", status="passed", ended=10.0, **fields):
    """Stage entry of a run record, passed by default."""
    return {
        "stage": stage,
        "instance": instance,
        "status": status,
        "directory": f"stages/{stage}/{instance}/attempt-1".replace("//", "/"),
        "started_at": ended - 1.0,
        "ended_at": ended if status != "running" else None,
        "products": {},
        "reused": None,
        **fields,
    }


def record(*entries):
    """Run record that holds the given stage entries."""
    keys = (f"{e['stage']}[{e['instance']}]" if e["instance"] else e["stage"] for e in entries)
    return {"run_id": "a" * 32, "stages": dict(zip(keys, entries, strict=True))}


def build(found, directory, **options):
    """Deployment status of a record for fleet-a on the ssh target."""
    last = options.pop("last_stage", "monitoring")
    return deployment_status.build(found, directory, ORDER, last, "fleet-a", "ssh", **options)


@pytest.fixture
def passed():
    """Run record with every stage up to monitoring passed."""
    stages = ORDER[: ORDER.index("monitoring") + 1]
    return record(*(entry(stage, ended=float(index)) for index, stage in enumerate(stages, 23)))


def test_build_lists_the_stages_up_to_the_last_one_in_graph_order(tmp_path):
    found = record(
        entry("trial"), entry("roles", "h2"), entry("roles", "h1"), entry("access", "h1")
    )

    document = build(found, tmp_path)

    assert document["schema"] == "narwhal.deployment-status"
    assert [(s["stage"], s["instance"]) for s in document["stages"]] == [
        ("access", "h1"),
        ("roles", "h1"),
        ("roles", "h2"),
    ]


def test_build_sets_last_passed_when_every_stage_up_to_the_last_passed(tmp_path, passed):
    assert build(passed, tmp_path)["last_passed_at"] == 50.0


def test_build_keeps_the_previous_last_passed_after_a_failed_run(tmp_path, passed):
    passed["stages"]["roles"] = entry("roles", status="failed")

    document = build(passed, tmp_path, previous={"last_passed_at": 7.0})

    assert document["last_passed_at"] == 7.0


def test_build_leaves_out_the_failed_stage_of_an_instance_that_left(tmp_path, passed):
    left = entry("engine-check", "engine-9", "invalidated", invalidation=LEFT_FLEET)
    passed["stages"]["engine-check[engine-9]"] = left

    found = build(passed, tmp_path)

    assert found["last_passed_at"] is not None
    assert "engine-9" not in [stage["instance"] for stage in found["stages"]]


def test_build_dates_reused_evidence_by_its_measurement(tmp_path):
    reused = {"run_id": "b" * 32, "measured_at": 3.0}
    found = record(entry("profile", reused=reused), entry("preflight", "r1", ended=12.0))

    document = build(found, tmp_path)

    assert (document["profiled_at"], document["qualified_at"]) == (3.0, 12.0)
    assert document["stages"][0]["reused_from"] == "b" * 32


def test_build_reports_the_lowest_bandwidth_and_highest_budget_of_each_edge(tmp_path):
    samples = [
        {"measured_gbps": 40.0, "roles": {"engine-1": {"required_gbps": 5.0}}},
        {"measured_gbps": 30.0, "roles": {"engine-2": {"required_gbps": 9.0}}},
    ]
    edge = entry("fabric-edge", "h1-h2")
    (tmp_path / edge["directory"]).mkdir(parents=True)
    (tmp_path / edge["directory"] / deployment_status.EDGE_RESULTS).write_text(json.dumps(samples))

    document = build(record(edge, entry("fabric-edge", "h2-h1")), tmp_path)

    assert document["fabric"] == [{"edge": "h1-h2", "measured_gbps": 30.0, "budget_gbps": 9.0}]


def test_build_names_each_attested_engine_by_its_binding(tmp_path):
    found = record(
        entry("attest-capture", "engine-2", products={"binding": "sha256:b"}),
        entry("attest-capture", "engine-1", status="failed", products={"binding": "sha256:a"}),
    )

    engines = build(found, tmp_path)["engines"]

    assert engines == [{"iid": "n2", "generation": "sha256:b", "attested_at": 10.0}]


def test_build_lists_the_engine_nodes_it_is_given(tmp_path):
    nodes = [{"iid": "n2", "node": "b", "ready": 0}, {"iid": "n1", "node": "a", "ready": 1}]

    document = build(record(), tmp_path, engine_nodes=nodes)

    assert document["engine_nodes"] == [
        {"iid": "n1", "node": "a", "ready": True},
        {"iid": "n2", "node": "b", "ready": False},
    ]


def write_limits(directory, fleet):
    """Write the fleet file of a passed fleet-limits stage and return its record."""
    found = entry("fleet-limits")
    (directory / found["directory"]).mkdir(parents=True)
    (directory / found["directory"] / "fleet.json").write_text(fleet)
    return record(found)


@pytest.mark.parametrize(
    ("fleet", "targets"),
    [
        pytest.param(
            '{"slo": {"ttft_s": 2.0, "tpot_s": 0.1}}',
            {"ttft_s": 2.0, "tpot_s": 0.1, "origin": "configured"},
            id="configured",
        ),
        pytest.param(
            '{"slo": {"ttft_s": 2.0, "tpot_s": 0.1, "origin": "derived"}}',
            {"ttft_s": 2.0, "tpot_s": 0.1, "origin": "derived"},
            id="derived",
        ),
        pytest.param('{"slo": []}', None, id="no-slo"),
        pytest.param("{", None, id="unreadable"),
    ],
)
def test_slo_reads_the_targets_fleet_limits_wrote(tmp_path, fleet, targets):
    assert deployment_status.slo(write_limits(tmp_path, fleet), tmp_path) == targets


def test_slo_is_none_before_fleet_limits_passes(tmp_path):
    assert deployment_status.slo(record(entry("fleet-limits", status="failed")), tmp_path) is None
