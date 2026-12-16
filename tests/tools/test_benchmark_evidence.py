"""Tests for the GPU usage that the benchmark evidence collector records."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
import pytest

from tools.measurement import benchmark_evidence
from tools.measurement.benchmark_evidence import (
    EvidenceCollector,
    gpu_evidence,
    measured_requests,
)

UUID = "GPU-00000000-0000-0000-0000-000000000000"
OTHER = "GPU-00000000-0000-0000-0000-000000000001"
SILENT = "GPU-00000000-0000-0000-0000-000000000002"


def record(
    ttft_ms: float, start_s: float = 11.0, end_s: float = 13.0, warmup: bool = False
) -> dict:
    """AIPerf record of a completed one-token request between two wall-clock times."""
    phase = "warmup" if warmup else "profiling"
    return {
        "metadata": {
            "x_request_id": "r",
            "benchmark_phase": phase,
            "request_start_ns": int(start_s * 1e9),
            "request_end_ns": int(end_s * 1e9),
        },
        "metrics": {
            "time_to_first_token": {"value": ttft_ms, "unit": "ms"},
            "output_sequence_length": {"value": 1, "unit": "tokens"},
        },
        "error": None,
    }


def write_records(path, rows) -> None:
    """Write AIPerf records as JSON lines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")


SLO = {"ttft_s": 0.5, "tpot_s": 0.1}
MEASURED = [record(100.0, 11.0, 12.0), record(200.0, 11.5, 13.0), record(900.0, 12.0, 12.5)]


@pytest.mark.parametrize(("slo", "qualified"), [(SLO, 2), (None, None)], ids=["slo", "no-slo"])
def test_measured_requests_count_qualified_requests_and_span(tmp_path, slo, qualified):
    path = tmp_path / "records.jsonl"
    write_records(path, [*MEASURED, record(100.0, 1.0, 20.0, warmup=True)])

    assert measured_requests(path, slo) == (qualified, (11.0, 13.0))


def test_measured_requests_skip_blank_lines(tmp_path):
    path = tmp_path / "records.jsonl"
    path.write_text("\n".join([json.dumps(MEASURED[0]), "", json.dumps(MEASURED[1])]) + "\n")

    assert measured_requests(path, SLO) == (2, (11.0, 13.0))


@pytest.mark.parametrize(
    "row",
    [
        {"note": "not a record"},
        [],
        MEASURED[0] | {"metadata": []},
        MEASURED[0] | {"metrics": []},
        MEASURED[0] | {"error": "x"},
    ],
    ids=["no-metadata", "not-an-object", "metadata-list", "metrics-list", "error-text"],
)
def test_measured_requests_refuse_a_row_that_is_not_a_record(tmp_path, row):
    path = tmp_path / "records.jsonl"
    write_records(path, [MEASURED[0], row])

    with pytest.raises(ValueError, match=r"records\.jsonl:2: not an AIPerf record"):
        measured_requests(path, SLO)


@pytest.fixture
def collect(tmp_path, monkeypatch, benchmark_identity):
    """Runner of one evidence collection against fake router, engine and GPU exporter routes."""
    energy = iter([1000.0, 1600.0])
    state = {"journal_run": "run-1"}
    clock = iter([10.0, 14.0])
    reads: dict[str, int] = {}

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/narwhal/state":
            return httpx.Response(200, json=state)
        reads[request.url.host] = reads.get(request.url.host, 0) + 1
        if request.url.host == "down" or (request.url.host, reads[request.url.host]) in {
            ("gpus-first", 2),
            ("gpus-last", 1),
        }:
            return httpx.Response(503)
        if request.url.host in {"gpus-b", "gpus-last"}:
            labels = f'gpu="0",UUID="{OTHER}",Hostname="node-b"'
            text = (
                f"DCGM_FI_DEV_GPU_UTIL_RATIO{{{labels}}} 1.0\n"
                f"DCGM_FI_DEV_BOARD_POWER_WATTS{{{labels}}} 700.0\n"
            )
            return httpx.Response(200, text=text)
        if request.url.host in {"gpus", "gpus-first"}:
            labels = f'gpu="0",UUID="{UUID}",Hostname="node"'
            text = (
                f"DCGM_FI_DEV_GPU_UTIL_RATIO{{{labels}}} 0.5\n"
                f"DCGM_FI_DEV_BOARD_POWER_WATTS{{{labels}}} 150.0\n"
                f"DCGM_FI_DEV_GPU_ENERGY_JOULES_TOTAL{{{labels}}} {next(energy)}\n"
                f'DCGM_FI_DEV_GPU_UTIL_RATIO{{gpu="1",UUID="{OTHER}"}} 1.0\n'
            )
            return httpx.Response(200, text=text)
        return httpx.Response(200, text="")

    real = httpx.Client
    monkeypatch.setattr(
        benchmark_evidence.httpx,
        "Client",
        lambda **options: real(transport=httpx.MockTransport(reply), **options),
    )
    clocks = SimpleNamespace(time=lambda: next(clock), monotonic=time.monotonic)
    monkeypatch.setattr(benchmark_evidence, "time", clocks)
    for name in ("journal.jsonl", "fleet.json", "profiles.json"):
        (tmp_path / name).write_text("")

    def run(
        gpu_metrics: dict | None, slo: dict | None, pools: dict | None = None
    ) -> tuple[dict, dict]:
        if pools:
            state["pools"] = pools
        config = {
            "journal_path": str(tmp_path / "journal.jsonl"),
            "fleet_path": str(tmp_path / "fleet.json"),
            "profiles_path": str(tmp_path / "profiles.json"),
            "sample_interval_s": 3600,
            "engine_metrics_urls": {"n1": "http://n1/metrics"},
            "identity": benchmark_identity,
        }
        if gpu_metrics is not None:
            config["gpu_metrics"] = gpu_metrics
        point = {"id": "p1", "workload": {"requests": 3}}
        collector = EvidenceCollector(config, "http://router", point, tmp_path, {}, slo)
        collector.start()
        evidence = collector.finish()
        return evidence, json.loads((tmp_path / "summary.shareable.json").read_text())

    return run


EXPORTERS = {"n1": {"url": "http://gpus:9400/metrics", "gpus": [UUID]}}


@pytest.fixture
def measured(tmp_path):
    """AIPerf records of the point, with two of three requests within the SLO."""
    write_records(tmp_path / "aiperf" / "profile_export.jsonl", MEASURED)


@pytest.mark.usefixtures("measured")
def test_evidence_spans_the_measured_requests(collect):
    gpu = collect(EXPORTERS, SLO)[0]["gpu"]

    assert (gpu["span_s"], gpu["span_source"]) == (2.0, "requests")


@pytest.mark.usefixtures("measured")
def test_evidence_integrates_gpu_usage_over_the_span(collect):
    gpu = collect(EXPORTERS, SLO)[0]["gpu"]

    assert (gpu["allocated_gpu_s"], gpu["busy_gpu_s"], gpu["energy_j"]) == (2.0, 1.0, 300.0)


@pytest.mark.usefixtures("measured")
def test_evidence_divides_energy_by_qualified_requests(collect):
    gpu = collect(EXPORTERS, SLO)[0]["gpu"]

    assert (gpu["qualified_requests"], gpu["energy_per_qualified_request_j"]) == (2, 150.0)


@pytest.mark.usefixtures("measured")
def test_evidence_names_each_gpu_by_engine_and_uuid(collect):
    gpu = collect(EXPORTERS, SLO)[0]["gpu"]

    assert [(item["engine"], item["gpu"]) for item in gpu["per_gpu"]] == [("n1", UUID)]


def test_evidence_reads_the_attainment_client_records(collect, tmp_path):
    write_records(tmp_path / "custom" / "p1.jsonl", MEASURED)
    slo = SLO | {"client_records": "{point_dir}/custom/{point_id}.jsonl"}

    evidence, _ = collect(EXPORTERS, slo)

    assert (evidence["gpu"]["span_source"], evidence["gpu"]["qualified_requests"]) == (
        "requests",
        2,
    )


@pytest.mark.usefixtures("measured")
def test_evidence_without_attainment_leaves_qualified_requests_unknown(collect):
    gpu = collect(EXPORTERS, None)[0]["gpu"]

    assert (gpu["qualified_requests"], gpu["energy_per_qualified_request_j"]) == (None, None)


def test_evidence_without_request_times_leaves_energy_per_request_unknown(collect, tmp_path):
    rows = [record(100.0), record(200.0)]
    for row in rows:
        del row["metadata"]["request_start_ns"], row["metadata"]["request_end_ns"]
    write_records(tmp_path / "aiperf" / "profile_export.jsonl", rows)

    gpu = collect(EXPORTERS, SLO)[0]["gpu"]

    assert (gpu["qualified_requests"], gpu["energy_per_qualified_request_j"]) == (2, None)


def test_evidence_without_client_records_spans_the_samples(collect):
    evidence, _ = collect(EXPORTERS, SLO)

    assert (evidence["gpu"]["span_s"], evidence["gpu"]["span_source"]) == (4.0, "samples")


@pytest.fixture
def unreadable(tmp_path):
    """Client records file whose only row is something other than an AIPerf record."""
    write_records(tmp_path / "aiperf" / "profile_export.jsonl", [{"note": "not a record"}])


@pytest.mark.usefixtures("unreadable")
def test_evidence_reports_unreadable_client_records(collect):
    evidence, _ = collect(EXPORTERS, SLO)

    assert [item["kind"] for item in evidence["diagnostics"]].count("gpu_records_error") == 1


@pytest.mark.usefixtures("unreadable")
def test_evidence_with_unreadable_client_records_spans_the_samples(collect):
    evidence, _ = collect(EXPORTERS, SLO)

    assert evidence["gpu"]["span_source"] == "samples"


@pytest.mark.usefixtures("measured")
def test_evidence_counts_a_configured_gpu_that_never_reports(collect):
    gpu = collect({"n1": EXPORTERS["n1"] | {"gpus": [UUID, SILENT]}}, SLO)[0]["gpu"]

    assert (gpu["gpus"], gpu["energy_per_qualified_request_j"]) == (2, None)


@pytest.mark.usefixtures("unreadable")
def test_shareable_evidence_keeps_the_point_directory_out_of_diagnostics(collect, tmp_path):
    _, shareable = collect(EXPORTERS, SLO)

    assert "profile_export.jsonl:1" in json.dumps(shareable["diagnostics"])
    assert str(tmp_path) not in json.dumps(shareable)


@pytest.mark.usefixtures("measured")
def test_shareable_evidence_names_engines_and_gpus_by_position(collect):
    _, shareable = collect(EXPORTERS, SLO)

    gpu = shareable["gpu"]
    assert [(item["engine"], item["gpu"]) for item in gpu["per_gpu"]] == [("engine-1", "gpu-1")]
    assert list(gpu["engines"]) == ["engine-1"]


@pytest.mark.usefixtures("measured")
def test_shareable_evidence_leaves_out_the_gpu_uuids(collect):
    _, shareable = collect(EXPORTERS, SLO)

    assert UUID not in json.dumps(shareable)


def test_evidence_without_gpu_exporters_records_no_gpu_usage(collect):
    evidence, shareable = collect(None, SLO)

    assert evidence["gpu"] is None
    assert shareable["gpu"] is None


def test_evidence_without_a_qualified_request_leaves_energy_per_request_unknown(collect, tmp_path):
    write_records(tmp_path / "aiperf" / "profile_export.jsonl", [record(900.0)])

    evidence, _ = collect(EXPORTERS, SLO)

    assert (
        evidence["gpu"]["qualified_requests"],
        evidence["gpu"]["energy_per_qualified_request_j"],
    ) == (0, None)


@pytest.mark.parametrize(
    "exporter",
    [{"url": "http://down:9400/metrics", "gpus": [UUID]}, EXPORTERS["n1"] | {"gpus": [SILENT]}],
    ids=["scrape-fails", "gpu-absent"],
)
def test_evidence_without_a_gpu_reading_records_no_gpu_usage(collect, exporter):
    evidence, _ = collect({"n1": exporter}, SLO)

    assert evidence["gpu"] is None


def test_shareable_evidence_names_a_failed_gpu_scrape(collect):
    _, shareable = collect({"n1": {"url": "http://down:9400/metrics", "gpus": [UUID]}}, SLO)

    errors = [
        item["targets"] for item in shareable["diagnostics"] if item["kind"] == "scrape_error"
    ]
    assert errors == [["gpu-metrics"], ["gpu-metrics"]]


@pytest.fixture
def two_engines(collect, monkeypatch):
    """GPU exporters of two engines, with a clock for both reads of each sample."""
    clock = iter([10.0, 10.5, 14.0, 14.5])
    clocks = SimpleNamespace(time=lambda: next(clock), monotonic=time.monotonic)
    monkeypatch.setattr(benchmark_evidence, "time", clocks)
    return EXPORTERS | {"n2": {"url": "http://gpus-b:9400/metrics", "gpus": [OTHER]}}


def test_evidence_spans_the_reads_of_every_exporter(collect, two_engines):
    gpu = collect(two_engines, SLO)[0]["gpu"]

    assert (gpu["span_s"], gpu["energy_source"]) == (3.5, "mixed")


def test_evidence_reads_each_engine_from_its_own_exporter(collect, two_engines):
    evidence, _ = collect(two_engines, SLO)

    busy = {engine: value["busy_share"] for engine, value in evidence["gpu"]["engines"].items()}
    assert busy == {"n1": 0.5, "n2": 1.0}


def test_evidence_counts_each_sample_once(collect, two_engines):
    evidence, _ = collect(two_engines, SLO)

    assert evidence["gpu"]["samples"] == 2


def test_evidence_reads_a_shared_exporter_once_for_each_sample(collect):
    exporters = EXPORTERS | {"n2": EXPORTERS["n1"] | {"gpus": [OTHER]}}

    gpu = collect(exporters, SLO)[0]["gpu"]

    assert (gpu["span_s"], gpu["engines"]["n2"]["busy_share"]) == (4.0, 1.0)


def test_disjoint_exporter_reads_span_all_samples(collect):
    exporters = {
        "n1": {"url": "http://gpus-first:9400/metrics", "gpus": [UUID]},
        "n2": {"url": "http://gpus-last:9400/metrics", "gpus": [OTHER]},
    }

    gpu = collect(exporters, SLO)[0]["gpu"]

    assert (gpu["span_s"], gpu["span_source"]) == (4.0, "samples")


def test_evidence_of_an_exporter_read_once_spans_no_time(collect, monkeypatch):
    clock = iter([10.0, 14.0, 14.5])
    clocks = SimpleNamespace(time=lambda: next(clock), monotonic=time.monotonic)
    monkeypatch.setattr(benchmark_evidence, "time", clocks)
    exporters = EXPORTERS | {"n2": {"url": "http://gpus-last:9400/metrics", "gpus": [OTHER]}}

    gpu = collect(exporters, SLO)[0]["gpu"]

    assert (gpu["span_s"], gpu["span_source"]) == (0.0, "samples")


def test_evidence_of_one_gpu_read_leaves_energy_unknown(collect):
    exporters = {"n1": {"url": "http://gpus-first:9400/metrics", "gpus": [UUID]}}

    gpu = collect(exporters, SLO)[0]["gpu"]

    assert (gpu["span_s"], gpu["energy_j"]) == (0.0, None)


def test_shareable_evidence_names_engines_as_the_role_timeline_does(collect):
    _, shareable = collect(EXPORTERS, SLO, {"prefill": ["n2"], "decode": ["n1"]})

    [entry] = shareable["role_timeline"]
    assert list(shareable["gpu"]["engines"]) == entry["pools"]["decode"]


@pytest.mark.usefixtures("unreadable")
def test_evidence_without_gpu_exporters_reads_no_client_records(collect):
    evidence, _ = collect(None, SLO)

    assert "gpu_records_error" not in [item["kind"] for item in evidence["diagnostics"]]


@pytest.mark.parametrize("field", ["request_start_ns", "request_end_ns"], ids=["start", "end"])
def test_measured_requests_leave_out_a_record_without_a_time(tmp_path, field):
    cancelled = record(100.0, 10.0, 20.0)
    del cancelled["metadata"][field]
    path = tmp_path / "records.jsonl"
    write_records(path, [*MEASURED, cancelled])

    assert measured_requests(path, None) == (None, (11.0, 13.0))


def test_measured_requests_refuse_a_truncated_record(tmp_path):
    path = tmp_path / "records.jsonl"
    path.write_text(json.dumps(MEASURED[0]) + '\n{"metadata": {"x_request_id": "r"\n')

    with pytest.raises(ValueError, match=r"records\.jsonl:2:"):
        measured_requests(path, SLO)


def test_disjoint_exporter_windows_span_every_read():
    exporters = {
        "n1": {"url": "http://a:9400/metrics", "gpus": [UUID]},
        "n2": {"url": "http://b:9400/metrics", "gpus": [OTHER]},
    }
    samples = [
        {name: f'DCGM_FI_DEV_GPU_UTIL_RATIO{{UUID="{gpu}"}} 0.5\n', "read_at": {name: at}}
        for name, gpu, at in [
            ("gpu:0", UUID, 10.0),
            ("gpu:0", UUID, 11.0),
            ("gpu:1", OTHER, 13.0),
            ("gpu:1", OTHER, 14.0),
        ]
    ]

    gpu = gpu_evidence(samples, exporters, None, None)

    assert (gpu["span_s"], gpu["span_source"]) == (4.0, "samples")
