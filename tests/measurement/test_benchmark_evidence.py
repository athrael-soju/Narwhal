"""Tests for the GPU usage that the benchmark evidence collector records."""

from __future__ import annotations

import json

import httpx
import pytest

from tools.measurement import benchmark_evidence
from tools.measurement.benchmark_evidence import EvidenceCollector, qualified_requests

UUID = "GPU-00000000-0000-0000-0000-000000000000"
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


def record(ttft_ms: float, *, warmup: bool = False) -> dict:
    """AIPerf record of a completed one-token request."""
    phase = "warmup" if warmup else "profiling"
    return {
        "metadata": {"x_request_id": "r", "benchmark_phase": phase},
        "metrics": {
            "time_to_first_token": {"value": ttft_ms, "unit": "ms"},
            "output_sequence_length": {"value": 1, "unit": "tokens"},
        },
        "error": None,
    }


def test_qualified_requests_count_measured_requests_within_the_slo():
    rows = [record(100.0), record(900.0), record(100.0, warmup=True), {"note": "not a record"}]
    text = "\n".join(json.dumps(row) for row in rows) + "\n"

    assert qualified_requests(text, {"ttft_s": 0.5, "tpot_s": 0.1}) == 1


@pytest.fixture
def collect(tmp_path, monkeypatch):
    """Runner of one evidence collection against fake router, engine and GPU exporter routes."""
    energy = iter([1000.0, 1600.0])
    clock = iter([10.0, 14.0])

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/narwhal/state":
            return httpx.Response(200, json={"journal_run": "run-1"})
        if request.url.host == "gpus":
            labels = f'gpu="0",UUID="{UUID}"'
            text = (
                f"DCGM_FI_DEV_GPU_UTIL_RATIO{{{labels}}} 0.5\n"
                f"DCGM_FI_DEV_BOARD_POWER_WATTS{{{labels}}} 150.0\n"
                f"DCGM_FI_DEV_GPU_ENERGY_JOULES_TOTAL{{{labels}}} {next(energy)}\n"
            )
            return httpx.Response(200, text=text)
        return httpx.Response(200, text="")

    real = httpx.Client
    monkeypatch.setattr(
        benchmark_evidence.httpx,
        "Client",
        lambda **options: real(transport=httpx.MockTransport(reply), **options),
    )
    monkeypatch.setattr(benchmark_evidence.time, "monotonic", lambda: next(clock))
    for name in ("journal.jsonl", "fleet.json", "profiles.json"):
        (tmp_path / name).write_text("")
    client = tmp_path / "client" / "requests.jsonl"
    client.parent.mkdir()
    client.write_text("\n".join(json.dumps(record(ms)) for ms in (100.0, 200.0, 900.0)) + "\n")

    def run(gpu_metrics: list | None, slo: dict | None) -> tuple[dict, dict]:
        config = {
            "journal_path": str(tmp_path / "journal.jsonl"),
            "fleet_path": str(tmp_path / "fleet.json"),
            "profiles_path": str(tmp_path / "profiles.json"),
            "sample_interval_s": 3600,
            "engine_metrics_urls": {"e0": "http://e0/metrics"},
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


def test_evidence_records_gpu_energy_per_qualified_request(collect):
    exporters = [{"url": "http://gpus:9400/metrics", "gpus": ["0"]}]

    evidence, shareable = collect(exporters, {"ttft_s": 0.5, "tpot_s": 0.1})

    gpu = evidence["gpu"]
    assert (gpu["gpus"], gpu["allocated_gpu_s"], gpu["busy_gpu_s"]) == (1, 4.0, 2.0)
    assert (gpu["energy_j"], gpu["energy_source"]) == (600.0, "counter")
    assert (gpu["qualified_requests"], gpu["energy_per_qualified_request_j"]) == (2, 300.0)
    assert gpu["per_gpu"][0]["gpu"] == f"0:{UUID}"
    assert shareable["gpu"]["per_gpu"][0]["gpu"] == "gpu-1"
    assert UUID not in json.dumps(shareable)


def test_evidence_without_attainment_counts_no_qualified_request(collect):
    evidence, _ = collect([{"url": "http://gpus:9400/metrics"}], None)

    assert evidence["gpu"]["energy_j"] == 600.0
    assert evidence["gpu"]["energy_per_qualified_request_j"] is None


def test_evidence_without_gpu_exporters_records_no_gpu_usage(collect):
    evidence, shareable = collect(None, {"ttft_s": 0.5, "tpot_s": 0.1})

    assert evidence["gpu"] is None
    assert shareable["gpu"] is None
