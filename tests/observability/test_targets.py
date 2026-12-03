"""Tests for the scrape targets of the engines."""

from __future__ import annotations

import pytest

from narwhal.config import SLO, EngineSpec, FleetConfig
from narwhal.engines.attestation import ENGINE_METRICS_PATH
from narwhal.observability.targets import scrape_targets


def fleet(backend: str, key_env: str = "", *engines: EngineSpec) -> FleetConfig:
    """Fleet configuration with a backend, an engine key variable and engines."""
    return FleetConfig(
        model="m",
        engines=list(engines),
        slo=SLO(ttft_s=2.0, tpot_s=0.1),
        backend=backend,
        engine_api_key_env=key_env,
    )


SIDECAR = EngineSpec(
    "e0", "http://10.0.0.5:8000", attestation_url="https://10.0.0.5:8010/v1/attestation"
)


@pytest.mark.parametrize(
    ("backend", "path"),
    [("vllm", "/metrics"), ("trtllm", "/prometheus/metrics")],
)
def test_each_engine_is_scraped_at_its_backend_metrics_path(backend, path):
    engine = EngineSpec("e0", "http://user:secret@10.0.0.5:8000/base/")
    config = fleet(backend, "", engine)

    [group] = scrape_targets(config, config.engines)

    assert group == {
        "targets": ["10.0.0.5:8000"],
        "labels": {
            "iid": "e0",
            "backend": backend,
            "__scheme__": "http",
            "__metrics_path__": f"/base{path}",
        },
    }


def test_a_keyed_engine_whose_metrics_need_the_key_is_scraped_through_its_sidecar():
    config = fleet("sglang", "ENGINE_KEY", SIDECAR)

    [group] = scrape_targets(config, config.engines)

    assert group["targets"] == ["10.0.0.5:8010"]
    assert group["labels"]["__scheme__"] == "https"
    assert group["labels"]["__metrics_path__"] == ENGINE_METRICS_PATH


@pytest.mark.parametrize(
    ("backend", "key_env", "engine"),
    [
        ("sglang", "", SIDECAR),
        ("vllm", "ENGINE_KEY", SIDECAR),
        ("sglang", "ENGINE_KEY", EngineSpec("e0", "http://10.0.0.5:8000")),
    ],
    ids=["no-key", "metrics-need-no-key", "no-sidecar"],
)
def test_an_engine_is_scraped_directly_otherwise(backend, key_env, engine):
    config = fleet(backend, key_env, engine)

    [group] = scrape_targets(config, config.engines)

    assert group["targets"] == ["10.0.0.5:8000"]
    assert group["labels"]["__metrics_path__"] == "/metrics"
