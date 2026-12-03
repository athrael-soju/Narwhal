"""Fleet documents and fleet files for the `narwhal.config` tests."""

from __future__ import annotations

import copy
import itertools
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from narwhal.config import SLO, EngineSpec, FleetConfig

Document = dict[str, Any]


@pytest.fixture
def fleet() -> Document:
    """Return the smallest valid fleet document: two vLLM engines and an SLO."""
    return {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": "test-model",
        "engines": [
            {"iid": "p0", "url": "http://p0:8000", "role": "prefill"},
            {"iid": "d0", "url": "http://d0:8000", "role": "decode"},
        ],
        "slo": {"ttft_s": 2.0, "tpot_s": 0.1},
    }


@pytest.fixture
def config() -> FleetConfig:
    """Return a valid two-engine config built in code, with defaults elsewhere."""
    return FleetConfig(
        model="m",
        engines=[EngineSpec("e0", "http://e0:8000"), EngineSpec("e1", "http://e1:8000")],
        slo=SLO(ttft_s=2.0, tpot_s=0.1),
    )


@pytest.fixture
def complete_fleet() -> Document:
    """Return a valid fleet document that sets every field, each away from its default."""
    shared = {"group": "g0", "gpu_uuid": "GPU-0", "device_allowance": 0.9}
    return {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": "complete-model",
        "engines": [
            {
                "iid": "p0",
                "url": "http://p0:8000",
                "role": "prefill",
                "pin": True,
                "attestation_url": "http://p0:8010/v1/attestation",
                "shared_device": {**shared, "gpu_memory_utilization": 0.4},
            },
            {
                "iid": "d0",
                "url": "http://d0:8000",
                "role": "decode",
                "shared_device": {**shared, "gpu_memory_utilization": 0.5},
            },
            {"iid": "d1", "url": "http://d1:8000", "role": "decode"},
        ],
        "slo": {"ttft_s": 3.0, "tpot_s": 0.2, "router_overhead_s": 0.01, "origin": "derived"},
        "controller": {
            "monitor_interval_s": 0.5,
            "monitor_failure_limit": 4,
            "advisory": True,
            "min_prefill": 1,
            "min_decode": 2,
            "flip_history": 50,
            "thresholds": {
                "expand": 1.2,
                "shrink": 0.4,
                "cooldown_s": 5.0,
                "dwell_s": 1.0,
                "sustained_intervals": 2,
                "panic_ratio": 1.5,
                "flip_resident_guard": 3,
            },
            "reactive": {
                "window_s": 90.0,
                "confirmations": 3,
                "utilization": 0.7,
                "min_arrivals": 5,
                "demand_floor": 0.25,
                "movement_margin": 0.1,
                "step_s": 2.0,
                "evidence_span_s": 30.0,
                "evidence_max_span_s": 60.0,
                "evidence_min_arrivals": 6,
                "demand_rise_tolerance": 0.3,
                "decode_correction_min": 0.6,
                "decode_correction_max": 1.5,
                "decode_correction_alpha": 0.5,
                "decode_correction_min_samples": 4,
                "decode_recovery": True,
            },
        },
        "serving": {
            "admission": "open",
            "admission_margin": 0.2,
            "max_connections": 64,
            "request_timeout_s": 300.0,
            "prefill_timeout_s": 60.0,
            "graceful_timeout_s": 10.0,
            "queue_capacity": 8,
            "queue_timeout_s": 1.5,
            "max_attempts": 3,
            "retry_base_s": 0.2,
            "retry_cap_s": 2.0,
            "retry_budget": 5,
            "retry_replenish": 0.5,
            "max_request_bytes": 1024,
            "max_response_bytes": 2048,
            "prefill_on_decode": True,
        },
        "engine": {
            "backend": "vllm",
            "connector": "nixl",
            "dialect": "vllm",
            "tokenize": False,
            "chars_per_token": 4.2,
            "tokenize_timeout_s": 1.0,
            "engine_api_key_env": "NARWHAL_TEST_ENGINE_KEY",
            "control_connections": 9,
            "pool_timeout_s": 3.0,
            "connect_timeout_s": 4.0,
            "health_timeout_s": 6.0,
            "decode_read_timeout_s": 0.0,
            "first_token_timeout_s": 4.0,
            "first_token_calibration_path": "runs/calibration.json",
        },
        "recovery": {
            "eject_after": 2,
            "readmit_every": 5,
            "liveness_every": 4,
            "liveness_misses": 3,
            "engine_restart_policy": "whole_wave",
            "failure_quarantine_s": 15.0,
            "state_path": "state/router.json",
            "resume": True,
            "health": {
                "window_s": 20.0,
                "drift_band": 1.8,
                "min_samples": 4,
                "probation_windows": 2,
                "evict_windows": 4,
                "recovery_windows": 2,
                "probation_penalty_s": 0.5,
                "relative_band": 1.2,
            },
        },
        "profiles": {
            "path": "profiles/fleet.json",
            "max_decode_fit_mape": 0.04,
            "max_decode_cv_mape": 0.1,
        },
        "engine_contract": {
            "engine_version": "1.0.0",
            "image_digest": "sha256:" + "a" * 64,
            "transfer_version": "2.0",
            "connector_version": 2,
            "model_architecture": "TestForCausalLM",
            "model_dtype": "bfloat16",
            "kv_heads": 8,
            "head_size": 128,
            "hidden_layers": 32,
            "attention_backend": "TEST_ATTN",
            "kv_cache_dtype": "auto",
            "cross_layers_blocks": False,
            "hybrid_kv_cache_manager": False,
            "connector": "NixlConnector",
            "kv_role": "kv_both",
            "transfer_mode": "pull",
            "speculative_config": "none",
            "enforce_handshake_compat": True,
        },
        "hardware": {
            "accelerator": "test-accelerator",
            "accelerators_per_engine": 2,
            "tensor_parallel": 2,
        },
    }


@pytest.fixture
def write_fleet(tmp_path: Path) -> Callable[[object], Path]:
    """Return a function that writes a document to a new file and returns its path.

    Bytes and text are written as given; anything else is written as JSON.
    """
    names = (f"fleet-{n}.json" for n in itertools.count())

    def write(document: object) -> Path:
        path = tmp_path / next(names)
        if isinstance(document, bytes):
            path.write_bytes(document)
        else:
            path.write_text(document if isinstance(document, str) else json.dumps(document))
        return path

    return write


@pytest.fixture
def fleet_with(fleet: Document, write_fleet: Callable[[object], Path]) -> Callable[..., Path]:
    """Return a function that writes `base` (`fleet` by default) with dotted keys set.

    A key such as `controller.reactive.window_s` creates missing sections; a numeric part
    such as `engines.0.pin` indexes a list. The function returns the file's path.
    """

    def write(settings: Mapping[str, object], base: Document | None = None) -> Path:
        document = copy.deepcopy(fleet if base is None else base)
        for dotted, value in settings.items():
            *parents, key = dotted.split(".")
            node: Any = document
            for part in parents:
                node = node[int(part)] if isinstance(node, list) else node.setdefault(part, {})
            node[int(key) if isinstance(node, list) else key] = value
        return write_fleet(document)

    return write


@pytest.fixture
def set_env(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str | None], None]:
    """Return a function that sets an environment variable, or removes it for None."""

    def set_value(name: str, value: str | None) -> None:
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    return set_value
