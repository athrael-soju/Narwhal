"""Tests for node loss risks, engine node conditions and node probes."""

from __future__ import annotations

import json
import os

import pytest

from narwhal.deployment import remote
from narwhal.deployment.capacity import fabric
from narwhal.deployment.kubernetes import placement

THREE = {"engine-1": "a", "engine-2": "b", "engine-3": "b"}


def ready_node(status: str = "True") -> dict:
    """Node with a Ready condition of the given status."""
    return {"status": {"conditions": [{"type": "Ready", "status": status}]}}


def test_node_loss_risks_names_each_node_whose_loss_leaves_too_few_engines():
    assert placement.node_loss_risks({"engine-1": "a", "engine-2": "a", "engine-3": "b"}) == [
        "losing node a (engine-1, engine-2) leaves 1 engine"
    ]


def test_placement_roles_spread_two_prefill_engines_over_the_largest_nodes():
    nodes = {"engine-1": "a", "engine-2": "a", "engine-3": "b", "engine-4": "b"}

    assert placement.placement_roles(nodes) == {
        "engine-1": "prefill",
        "engine-2": "decode",
        "engine-3": "prefill",
        "engine-4": "decode",
    }


def test_role_loss_risks_names_a_node_that_holds_every_engine_of_a_role():
    assert placement.role_loss_risks({"engine-1": "a", "engine-2": "b", "engine-3": "c"}) == [
        "losing node a (engine-1) leaves no engine that starts as prefill"
    ]


@pytest.mark.parametrize(
    ("nodes", "parts"),
    [
        ({"engine-1": "a", "engine-2": "a", "engine-3": "b", "engine-4": "b"}, []),
        (THREE, ["can stop serving"]),
        ({"engine-1": "a", "engine-2": "b", "engine-3": "c"}, ["can leave a role empty"]),
    ],
    ids=["spread", "node-loss", "role-loss"],
)
def test_node_loss_note_names_how_a_node_loss_stops_the_fleet(nodes, parts):
    note = placement.node_loss_note(nodes)

    assert all(part in note for part in parts)
    assert bool(note) == bool(parts)


def test_engine_nodes_read_each_node_once_and_report_a_lost_one():
    reads = []
    nodes = {"a": ready_node(), "b": ready_node("Unknown")}

    found = placement.EngineNodes.read(
        lambda name: reads.append(name) or nodes.get(name),
        {f"NARWHAL_NODE_{n}_KUBERNETES_NODE": node for n, node in ((1, "a"), (2, "b"), (3, "b"))},
    )

    assert sorted(reads) == ["a", "b"]
    assert found.rows() == [
        {"iid": "n1", "node": "a", "ready": True},
        {"iid": "n2", "node": "b", "ready": False},
        {"iid": "n3", "node": "b", "ready": False},
    ]


def test_engine_nodes_ready_condition_carries_the_node_loss_note():
    found = placement.EngineNodes(THREE, {})

    status, reason, message = found.condition()

    assert (status, reason) == (True, "NodesReady")
    assert "losing node b" in message


def test_engine_nodes_not_ready_condition_counts_the_engines_left_by_role():
    roles = {"engine-1": "prefill", "engine-2": "decode", "engine-3": "decode"}
    found = placement.EngineNodes(THREE, {"b": "is Ready Unknown"}, roles)

    status, reason, message = found.condition()

    assert (status, reason) == (False, "NodeNotReady")
    assert "node b is Ready Unknown, with engine-2 (decode), engine-3 (decode)" in message
    assert "1 of 3 engines are on Ready nodes" in message
    assert "decode 0 of 2, prefill 1 of 1" in message


def test_hca_readings_reads_each_counter_line_of_the_probe():
    output = "x\nnarwhal-hca mlx5_0:1 12345\nnarwhal-hca mlx5_1:1 missing\nnarwhal-hca mlx5_2:1 "

    assert placement.hca_readings(output) == {
        "mlx5_0:1": None,
        "mlx5_1:1": "missing",
        "mlx5_2:1": "the counter read as empty",
    }


def test_interface_script_checks_its_tools_and_reads_each_hca_counter():
    script = placement.interface_script("host@sha256:x", ["mlx5_0:2", "mlx5_1"])

    assert "command -v ip" in script
    assert "/sys/class/infiniband/mlx5_0/ports/2/counters/port_xmit_data" in script
    assert "/sys/class/infiniband/mlx5_1/ports/1/counters/port_xmit_data" in script
    assert script.rstrip().endswith("echo narwhal-ports-read")


def test_engines_stopped_at_returns_the_latest_stop_of_any_discover_attempt(tmp_path):
    folder = tmp_path / "stages/discover"
    for attempt, content in (("attempt-1", {"wall": 50.5}), ("attempt-2", "{"), ("attempt-3", {})):
        (folder / attempt).mkdir(parents=True)
        marker = folder / attempt / "engines-stopped.json"
        marker.write_text(content if isinstance(content, str) else json.dumps(content))
    os.utime(folder / "attempt-3/engines-stopped.json", (10.0, 10.0))

    assert placement.engines_stopped_at(tmp_path) == 50.5
    assert placement.engines_stopped_at(tmp_path / "none") is None


@pytest.mark.parametrize(
    ("content", "found"),
    [('{"node": "gpu-b"}', {"node": "gpu-b"}), ("[1]", None), (None, None)],
    ids=["recorded", "malformed", "missing"],
)
def test_stale_inventory_returns_the_recorded_object(tmp_path, content, found):
    if content is not None:
        (tmp_path / "stale-inventory.json").write_text(content)

    assert placement.stale_inventory(tmp_path) == found


def test_recorded_engine_nodes_is_empty_without_a_passed_discover(tmp_path):
    assert placement.recorded_engine_nodes(tmp_path) == {}


@pytest.mark.parametrize(
    ("error", "host", "status"),
    [
        (remote.StepFailed("gpu-a", "discovery", 1, "rejected", "log"), "gpu-a", 1),
        (ValueError("broken"), "cluster", 4),
    ],
    ids=["step", "other"],
)
def test_engines_stopped_keeps_the_failure_and_says_the_fleet_is_down(error, host, status):
    found = placement.EnginesStopped(error)

    assert (found.host, found.context["exit_status"]) == (host, status)
    assert str(found).endswith("engines stopped for discovery; the fleet is not serving")


def test_held_hca_compares_the_allocated_hca_with_the_fleets():
    script = placement.held_hca(fabric.Rdma("mlx5_0", 1, 3, "RoCEv2"), ["engine-1", "engine-2"])

    assert "want=mlx5_0" in script
    assert "roles='engine-1, engine-2'" in script
    assert placement.held_hca(None, ["engine-1"]) == ""


def test_pointer_escapes_a_json_pointer_token():
    assert placement.pointer("a/b~c") == "a~1b~0c"
