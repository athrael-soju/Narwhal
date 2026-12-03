"""Tests for the fabric budget and the edge evidence."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from narwhal.deployment.capacity.fabric_budget import (
    budget,
    link_fingerprint,
    record_edge,
    reuse_edge,
    runtime_payload,
    sample_gbps,
    transfer_record,
)
from tests.deployment.capacity.conftest import (
    MODEL,
    PAGE_BYTES,
    REQUIRED_GBPS,
    iperf,
    layout,
    perftest,
    sha,
    transfer,
)

LAUNCH = b'{"tensor_parallel_size": 1}'
LINK = {
    "source_host": "node-1",
    "destination_host": "node-2",
    "source_address": "10.0.0.1",
    "destination_address": "10.0.0.2",
    "source_interface": "eth1",
    "destination_interface": "eth1",
    "source_route": '{"dev": "eth1"}',
    "destination_route": '{"dev": "eth1"}',
    "transport": "ucx_tcp",
    "tool_version": "iperf3 3.16 / iperf3 3.16",
    "test_parameters": {"port": 5201, "parallel": 1},
}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("prompt_tokens", 0),
        ("burst", 0),
        ("handoffs_per_s", 0.0),
        ("handoffs_per_s", float("inf")),
        ("transfer_budget_s", -1.0),
        ("headroom", 0.5),
    ],
)
def test_workload_rejects_a_value_out_of_range(workload, field, value):
    with pytest.raises(ValueError, match=field):
        replace(workload, **{field: value})


def test_budget_from_a_cache_layout_prices_the_padded_pages_of_every_rank(workload):
    result = budget(MODEL, LAUNCH, workload, runtime_layout=layout(LAUNCH, kv_cache_layout="NHD"))

    assert result["payload_bytes_per_handoff"] == 64 * PAGE_BYTES
    assert result["required_gbps"] == pytest.approx(REQUIRED_GBPS)
    assert result["kv_cache_layout"] == "NHD"
    assert result["model_config_sha256"] == sha(MODEL)
    assert result["launch_config_sha256"] == sha(LAUNCH)


def test_budget_prices_the_burst_rate_when_it_exceeds_the_peak_rate(workload):
    bursty = replace(workload, burst=4, transfer_budget_s=0.5)

    result = budget(MODEL, LAUNCH, bursty, runtime_layout=layout(LAUNCH))

    assert result["required_gbps"] == pytest.approx(8 * REQUIRED_GBPS)


def test_runtime_payload_rounds_each_rank_up_to_whole_pages_and_adds_extra_blocks():
    rank = {"layers": [{"layer": 0, "page_bytes": 10, "block_tokens": 16, "extra_blocks": 1}]}
    document = {
        "schema_version": 1,
        "sizing": "runtime_padded_page_upper_bound",
        "ranks": [{"rank": 1, **rank}, {"rank": 0, **rank}],
    }

    assert runtime_payload(document, 2, 1000) == 2 * (63 + 1) * 10


def test_budget_from_a_transfer_record_prices_the_measured_handoff(workload):
    record = transfer()

    result = budget(MODEL, LAUNCH, workload, transfer=record)

    assert result["layout"] == "measured_transfer"
    assert result["required_gbps"] == pytest.approx(REQUIRED_GBPS)
    assert result["transfer_record_sha256"] == sha(record)


def layer(**fields):
    """Cache layer with one-byte pages of 16 tokens."""
    return {"layer": 0, "page_bytes": 1, "block_tokens": 16, "extra_blocks": 0} | fields


@pytest.mark.parametrize(
    ("sources", "match"),
    [
        pytest.param({}, "one runtime layout or one transfer record", id="no-source"),
        pytest.param(
            {"runtime_layout": layout(LAUNCH), "transfer": transfer()},
            "one runtime layout",
            id="two-sources",
        ),
        pytest.param(
            {"runtime_layout": layout(b"{}")}, "differs from the model or launch", id="other-launch"
        ),
        pytest.param({"runtime_layout": layout(LAUNCH, 2)}, "every TP rank", id="extra-rank"),
        pytest.param(
            {"runtime_layout": layout(LAUNCH, layers=[layer(), layer()])},
            "distinct layers",
            id="duplicate-layer",
        ),
        pytest.param(
            {"runtime_layout": layout(LAUNCH, layers=[layer(extra_blocks=-1)])},
            "extra_blocks",
            id="negative-extra-blocks",
        ),
        pytest.param(
            {"runtime_layout": layout(LAUNCH, layers=[layer(page_bytes=0)])},
            "page_bytes",
            id="empty-page",
        ),
        pytest.param(
            {"runtime_layout": layout(LAUNCH, kv_cache_layout="")},
            "names no KV cache layout",
            id="blank-layout-name",
        ),
        pytest.param({"transfer": transfer(prompt_tokens=512)}, "prompt length", id="other-prompt"),
        pytest.param({"transfer": transfer(schema="other")}, "unsupported", id="other-schema"),
        pytest.param({"transfer": transfer(series="")}, "series", id="no-series"),
        pytest.param({"transfer": transfer(handoffs=0)}, "handoffs", id="no-handoffs"),
        pytest.param(
            {"transfer": transfer(metrics_sha256={"before.prom": "0" * 64})},
            "both metric snapshots",
            id="one-snapshot",
        ),
    ],
)
def test_budget_refuses_an_unusable_cache_source(workload, sources, match):
    with pytest.raises(ValueError, match=match):
        budget(MODEL, LAUNCH, workload, **sources)


def test_budget_refuses_ranks_that_resolved_different_cache_layouts(workload):
    document = json.loads(layout(LAUNCH, 2))
    document["ranks"][0]["kv_cache_layout"] = "NHD"
    document["ranks"][1]["kv_cache_layout"] = "HND"
    launch = b'{"tensor_parallel_size": 2}'
    document["launch_config_sha256"] = sha(launch)

    with pytest.raises(ValueError, match="different KV cache layouts"):
        budget(MODEL, launch, workload, runtime_layout=json.dumps(document).encode())


def test_transfer_record_returns_the_measured_payload_and_its_evidence():
    payload, evidence = transfer_record(transfer(), 1024)

    assert payload == 64 * PAGE_BYTES
    assert evidence["measured_handoffs"] == 8
    assert evidence["transfer_metrics_sha256"] == [sha(b"a 1\n"), sha(b"a 2\n")]


def test_a_tcp_sample_rate_is_the_receivers_aggregate_bitrate():
    assert sample_gbps("ucx_tcp", iperf(12.5, "a", "b").encode()) == pytest.approx(12.5)


def test_an_rdma_sample_rate_is_the_reports_average_column():
    assert sample_gbps("ucx_rdma", perftest(97.45).encode(), 1048576) == pytest.approx(97.45)


@pytest.mark.parametrize(
    ("transport", "data", "match"),
    [
        pytest.param("ucx_tcp", b'{"error": "refused"}', "refused", id="iperf-error"),
        pytest.param(
            "ucx_tcp",
            iperf(1, "a", "b").replace('"TCP"', '"UDP"').encode(),
            "UDP",
            id="udp",
        ),
        pytest.param("ucx_tcp", iperf(0, "a", "b").encode(), "received bitrate", id="zero-rate"),
        pytest.param("ucx_rdma", perftest(9, size=65536).encode(), "message size", id="size"),
        pytest.param("ucx_rdma", b"no columns\n", "no single", id="no-header"),
        pytest.param(
            "ucx_rdma",
            (perftest(9) + " 1048576 1 2 3 4\n").encode(),
            "one result row",
            id="two-rows",
        ),
        pytest.param("ucx_ib", b"", "ucx_ib", id="unknown-transport"),
    ],
)
def test_sample_gbps_refuses_an_unusable_sample(transport, data, match):
    with pytest.raises(ValueError, match=match):
        sample_gbps(transport, data, 1048576)


def test_link_fingerprint_ignores_field_order():
    reordered = dict(reversed(list(LINK.items())))

    assert link_fingerprint(reordered) == link_fingerprint(LINK)
    assert link_fingerprint(LINK | {"source_route": "{}"}) != link_fingerprint(LINK)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        pytest.param({"table": "main"}, "host, address, interface", id="extra-field"),
        pytest.param({"source_route": " "}, "source_route", id="blank-route"),
        pytest.param({"destination_host": "node-1"}, "two distinct hosts", id="one-host"),
        pytest.param({"transport": "tcp"}, "ucx_tcp or ucx_rdma", id="transport"),
        pytest.param({"test_parameters": {}}, "test parameters", id="no-parameters"),
        pytest.param({"test_parameters": {"port": None}}, "named values", id="unset-parameter"),
    ],
)
def test_link_fingerprint_refuses_an_incomplete_link_record(change, match):
    with pytest.raises(ValueError, match=match):
        link_fingerprint(LINK | change)


@pytest.fixture
def edge_files(tmp_path):
    """Link record, 25 Gbit/s sample and 10 Gbit/s budget of one edge."""
    paths = {name: tmp_path / name for name in ("link.json", "sample.json", "budget.json")}
    paths["link.json"].write_text(json.dumps(LINK))
    paths["sample.json"].write_text(iperf(25.0, "10.0.0.1", "10.0.0.2"))
    paths["budget.json"].write_text('{"required_gbps": 10.0}')
    return paths


@pytest.mark.parametrize(("required", "passed"), [(10.0, True), (30.0, False)])
def test_record_edge_writes_whether_the_sample_meets_the_roles_budget(
    edge_files, tmp_path, required, passed
):
    edge_files["budget.json"].write_text(json.dumps({"required_gbps": required}))
    out = tmp_path / "engine-1.evidence.json"

    evidence = record_edge(
        edge_files["link.json"],
        edge_files["budget.json"],
        edge_files["sample.json"],
        "engine-1",
        out,
    )

    assert json.loads(out.read_text()) == evidence
    assert (evidence["measured_gbps"], evidence["passed"]) == (pytest.approx(25.0), passed)
    assert evidence["link_sha256"] == link_fingerprint(LINK)
    assert out.stat().st_mode & 0o777 == 0o600


def test_reuse_edge_compares_the_retained_rate_with_a_new_budget(edge_files, tmp_path):
    evidence = tmp_path / "engine-1.evidence.json"
    paths = [edge_files[name] for name in ("link.json", "budget.json", "sample.json")]
    record_edge(*paths, "engine-1", evidence)
    edge_files["budget.json"].write_text('{"required_gbps": 30.0}')
    out = tmp_path / "engine-1.comparison.json"

    comparison = reuse_edge(
        edge_files["link.json"],
        evidence,
        edge_files["sample.json"],
        edge_files["budget.json"],
        "engine-1",
        out,
    )

    assert (comparison["required_gbps"], comparison["passed"]) == (30.0, False)
    assert comparison["source_evidence_sha256"] == sha(evidence.read_bytes())


def test_reuse_edge_refuses_a_sample_that_differs_from_its_evidence(edge_files, tmp_path):
    evidence = tmp_path / "engine-1.evidence.json"
    paths = [edge_files[name] for name in ("link.json", "budget.json", "sample.json")]
    record_edge(*paths, "engine-1", evidence)
    edge_files["sample.json"].write_text(iperf(99.0, "10.0.0.1", "10.0.0.2"))

    with pytest.raises(ValueError, match="retained sample differs"):
        reuse_edge(
            edge_files["link.json"],
            evidence,
            edge_files["sample.json"],
            edge_files["budget.json"],
            "engine-1",
            tmp_path / "out.json",
        )
