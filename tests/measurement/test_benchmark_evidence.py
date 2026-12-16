"""Tests for the GPU usage that the benchmark evidence collector records."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
import pytest

from tools.measurement import benchmark_evidence
from tools.measurement.benchmark_evidence import EvidenceCollector, measured_requests

UUID = "GPU-00000000-0000-0000-0000-000000000000"
OTHER = "GPU-00000000-0000-0000-0000-000000000001"
IDENTITY = {
    "narwhal_revision": "r",
    "model_id": "m",
    "benchmark_client_version": "c",
    "engine_image": "image",
    "engine_version": "v",
    "checkpoint_revision": "k",
    "gpu_shape": "8x B200",
    "gpu_allocation": {"e0": ["0"]},
    "initial_role_split": "1P1D",
}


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


def test_measured_requests_count_requests_within_the_slo_and_their_span(tmp_path):
    path = tmp_path / "records.jsonl"
    write_records(path, [*MEASURED, record(100.0, 1.0, 20.0, warmup=True)])

    assert measured_requests(path, SLO) == (2, (11.0, 13.0))
    assert measured_requests(path, None) == (None, (11.0, 13.0))


def test_measured_requests_refuse_a_row_that_is_not_a_record(tmp_path):
    path = tmp_path / "records.jsonl"
    write_records(path, [MEASURED[0], {"note": "not a record"}])

    with pytest.raises(ValueError, match=r"records\.jsonl:2: not an AIPerf record"):
        measured_requests(path, SLO)


@pytest.fixture
def collect(tmp_path, monkeypatch):
    """Runner of one evidence collection against fake router, engine and GPU exporter routes."""
    energy = iter([1000.0, 1600.0])
    clock = iter([10.0, 14.0])

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/narwhal/state":
            return httpx.Response(200, json={"journal_run": "run-1"})
        if request.url.host == "gpus":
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

    def run(gpu_metrics: dict | None, slo: dict | None) -> tuple[dict, dict]:
        config = {
            "journal_path": str(tmp_path / "journal.jsonl"),
            "fleet_path": str(tmp_path / "fleet.json"),
            "profiles_path": str(tmp_path / "profiles.json"),
            "sample_interval_s": 3600,
            "engine_metrics_urls": {"n1": "http://n1/metrics"},
            "identity": IDENTITY,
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


def test_evidence_records_gpu_energy_per_qualified_request_over_the_measured_span(
    collect, tmp_path
):
    write_records(tmp_path / "aiperf" / "profile_export.jsonl", MEASURED)

    evidence, _ = collect(EXPORTERS, SLO)

    gpu = evidence["gpu"]
    assert (gpu["span_s"], gpu["span_source"], gpu["samples"]) == (2.0, "requests", 2)
    assert (gpu["gpus"], gpu["allocated_gpu_s"], gpu["busy_gpu_s"]) == (1, 2.0, 1.0)
    assert (gpu["energy_j"], gpu["energy_source"]) == (300.0, "counter")
    assert (gpu["qualified_requests"], gpu["energy_per_qualified_request_j"]) == (2, 150.0)
    assert gpu["engines"]["n1"]["gpus"] == 1
    assert (gpu["per_gpu"][0]["engine"], gpu["per_gpu"][0]["gpu"]) == ("n1", UUID)


def test_evidence_reads_the_attainment_client_records(collect, tmp_path):
    write_records(tmp_path / "custom" / "p1.jsonl", MEASURED)
    slo = SLO | {"client_records": "{point_dir}/custom/{point_id}.jsonl"}

    evidence, _ = collect(EXPORTERS, slo)

    assert (evidence["gpu"]["span_source"], evidence["gpu"]["qualified_requests"]) == (
        "requests",
        2,
    )


def test_evidence_without_attainment_counts_no_qualified_request(collect, tmp_path):
    write_records(tmp_path / "aiperf" / "profile_export.jsonl", MEASURED)

    evidence, _ = collect(EXPORTERS, None)

    assert (evidence["gpu"]["energy_j"], evidence["gpu"]["span_source"]) == (300.0, "requests")
    assert evidence["gpu"]["qualified_requests"] is None
    assert evidence["gpu"]["energy_per_qualified_request_j"] is None


def test_evidence_without_client_records_spans_the_samples(collect):
    evidence, _ = collect(EXPORTERS, SLO)

    assert (evidence["gpu"]["span_s"], evidence["gpu"]["span_source"]) == (4.0, "samples")
    assert evidence["gpu"]["energy_j"] == 600.0


def test_evidence_reports_unreadable_client_records_and_spans_the_samples(collect, tmp_path):
    write_records(tmp_path / "aiperf" / "profile_export.jsonl", [{"note": "not a record"}])

    evidence, _ = collect(EXPORTERS, SLO)

    assert evidence["gpu"]["span_source"] == "samples"
    assert [item["kind"] for item in evidence["diagnostics"]].count("gpu_records_error") == 1


def test_evidence_counts_a_configured_gpu_that_never_reports(collect, tmp_path):
    write_records(tmp_path / "aiperf" / "profile_export.jsonl", MEASURED)
    silent = UUID.replace("0000-0000", "1111-1111", 1)

    evidence, _ = collect({"n1": EXPORTERS["n1"] | {"gpus": [UUID, silent]}}, SLO)

    assert (evidence["gpu"]["gpus"], evidence["gpu"]["energy_j"]) == (2, None)
    assert evidence["gpu"]["energy_per_qualified_request_j"] is None


def test_shareable_evidence_keeps_the_point_directory_out_of_diagnostics(collect, tmp_path):
    write_records(tmp_path / "aiperf" / "profile_export.jsonl", [{"note": "not a record"}])

    _, shareable = collect(EXPORTERS, SLO)

    assert "profile_export.jsonl:1" in json.dumps(shareable["diagnostics"])
    assert str(tmp_path) not in json.dumps(shareable)


def test_shareable_evidence_names_engines_and_gpus_by_position(collect, tmp_path):
    write_records(tmp_path / "aiperf" / "profile_export.jsonl", MEASURED)

    _, shareable = collect(EXPORTERS, SLO)

    assert list(shareable["gpu"]["engines"]) == ["engine-1"]
    assert (
        shareable["gpu"]["per_gpu"][0] | {"engine": "engine-1", "gpu": "gpu-1"}
        == (shareable["gpu"]["per_gpu"][0])
    )
    assert UUID not in json.dumps(shareable)
    assert "node" not in json.dumps(shareable)


def test_evidence_without_gpu_exporters_records_no_gpu_usage(collect):
    evidence, shareable = collect(None, SLO)

    assert evidence["gpu"] is None
    assert shareable["gpu"] is None
