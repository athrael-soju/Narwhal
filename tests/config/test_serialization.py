"""The fleet document of a config, the file `save` writes, and `inspect_config`."""

from __future__ import annotations

import json

import pytest

from narwhal.config.inspection import inspect_config
from narwhal.config.loading import load
from narwhal.config.serialization import document

DEFAULT_SECTIONS = {
    "controller": {
        "monitor_interval_s": 1.0,
        "monitor_failure_limit": 5,
        "advisory": False,
        "min_prefill": 1,
        "min_decode": 1,
        "flip_history": 1000,
        "thresholds": {
            "expand": 1.0,
            "shrink": 0.5,
            "cooldown_s": 10.0,
            "dwell_s": 0.0,
            "sustained_intervals": 3,
            "panic_ratio": 0.0,
            "flip_resident_guard": 0,
        },
        "reactive": {
            "window_s": 120.0,
            "confirmations": 2,
            "utilization": 0.8,
            "min_arrivals": 10,
            "demand_floor": 0.5,
            "movement_margin": 0.05,
            "step_s": 5.0,
            "evidence_span_s": 60.0,
            "evidence_max_span_s": 120.0,
            "evidence_min_arrivals": 10,
            "demand_rise_tolerance": 0.25,
            "decode_correction_min": 0.5,
            "decode_correction_max": 2.0,
            "decode_correction_alpha": 0.2,
            "decode_correction_min_samples": 8,
            "decode_recovery": False,
        },
    },
    "serving": {
        "admission": "predictive",
        "admission_margin": 0.0,
        "max_connections": 768,
        "request_timeout_s": 600.0,
        "prefill_timeout_s": 120.0,
        "graceful_timeout_s": 30.0,
        "queue_capacity": 0,
        "queue_timeout_s": 0.0,
        "max_attempts": 2,
        "retry_base_s": 0.1,
        "retry_cap_s": 1.0,
        "retry_budget": 10,
        "retry_replenish": 0.1,
        "max_request_bytes": 4194304,
        "max_response_bytes": 16777216,
        "prefill_on_decode": False,
    },
    "engine": {
        "backend": "vllm",
        "connector": "nixl",
        "dialect": "vllm",
        "tokenize": True,
        "chars_per_token": 3.8,
        "tokenize_timeout_s": 2.0,
        "engine_api_key_env": "",
        "control_connections": 4,
        "pool_timeout_s": 5.0,
        "connect_timeout_s": 10.0,
        "health_timeout_s": 5.0,
        "decode_read_timeout_s": 10.0,
        "first_token_timeout_s": 2.5,
        "first_token_calibration_path": "",
    },
    "recovery": {
        "eject_after": 3,
        "readmit_every": 10,
        "liveness_every": 10,
        "liveness_misses": 2,
        "engine_restart_policy": "individual",
        "failure_quarantine_s": 0.0,
        "state_path": "runs/state.json",
        "resume": False,
        "health": {
            "window_s": 30.0,
            "drift_band": 2.0,
            "min_samples": 3,
            "probation_windows": 3,
            "evict_windows": 5,
            "recovery_windows": 3,
            "probation_penalty_s": 1.5,
            "relative_band": 1.5,
        },
    },
    "profiles": {
        "path": "runs/profiles.json",
        "max_decode_fit_mape": 0.05,
        "max_decode_cv_mape": 0.13,
    },
}


def test_document_of_a_minimal_fleet_holds_every_documented_default(fleet, write_fleet):
    assert document(load(write_fleet(fleet))) == fleet | DEFAULT_SECTIONS


def test_document_of_a_complete_fleet_is_the_file_it_was_loaded_from(complete_fleet, write_fleet):
    assert document(load(write_fleet(complete_fleet))) == complete_fleet


@pytest.mark.parametrize(
    ("base", "settings"),
    [
        ("complete_fleet", {}),
        ("fleet", {"engine.backend": "sglang", "engine_contract": {"engine_version": "1"}}),
    ],
    ids=["complete", "contract-without-handshake-check"],
)
def test_a_saved_config_loads_back_equal(request, fleet_with, tmp_path, base, settings):
    config = load(fleet_with(settings, base=request.getfixturevalue(base)))
    saved = tmp_path / "saved.json"

    config.save(saved)

    assert load(saved) == config


def test_inspect_config_describes_the_fleet_file_layer(fleet, write_fleet):
    path = write_fleet(fleet)

    result = inspect_config(load(path), path)

    assert (result["schema"], result["schema_version"], result["scope"]) == (
        "narwhal.effective-config",
        2,
        "fleet_file",
    )


def test_inspect_config_reports_the_resolved_source_and_working_directory(
    fleet, write_fleet, tmp_path, monkeypatch
):
    path = write_fleet(fleet)
    work = tmp_path.resolve() / "work"
    work.mkdir()
    (tmp_path / "link.json").symlink_to(path)
    monkeypatch.chdir(work)

    result = inspect_config(load(path), "../link.json")

    assert result["source"] == str(path.resolve())
    assert result["working_directory"] == str(work)


def test_inspect_config_settings_spell_out_omitted_optional_values(fleet, write_fleet):
    path = write_fleet(fleet)
    config = load(path)
    expected = document(config)
    for row in expected["engines"]:
        row.update(pin=False, attestation_url="", shared_device=None)

    settings = inspect_config(config, path)["settings"]

    assert settings == expected | {"engine_contract": None, "hardware": None}


def test_inspect_config_shows_resolved_endpoints_and_never_the_engine_key(
    complete_fleet, fleet_with, monkeypatch
):
    monkeypatch.setenv("NARWHAL_TEST_URL", "http://resolved:9000")
    monkeypatch.setenv("NARWHAL_TEST_ENGINE_KEY", "secret-engine-key")
    path = fleet_with({"engines.2.url": "${NARWHAL_TEST_URL}"}, base=complete_fleet)

    result = inspect_config(load(path), path)

    assert result["settings"]["engines"][2]["url"] == "http://resolved:9000"
    assert result["settings"]["engine"]["engine_api_key_env"] == "NARWHAL_TEST_ENGINE_KEY"
    assert "secret-engine-key" not in json.dumps(result)


@pytest.mark.parametrize(
    ("settings", "derived"),
    [
        pytest.param(
            {},
            {
                "engine_count": 2,
                "control_connections": 4,
                "data_keepalive_connections": 384,
                "control_keepalive_connections": 2,
                "max_concurrent": 768,
                "http_retained_limit": 768,
                "uvicorn_graceful_timeout_s": 30,
            },
            id="defaults",
        ),
        pytest.param(
            {
                "serving.max_connections": 1,
                "serving.queue_capacity": 32,
                "serving.queue_timeout_s": 1.0,
                "serving.graceful_timeout_s": 0,
                "engine.control_connections": 1,
            },
            {
                "engine_count": 2,
                "control_connections": 1,
                "data_keepalive_connections": 1,
                "control_keepalive_connections": 1,
                "max_concurrent": 1,
                "http_retained_limit": 33,
                "uvicorn_graceful_timeout_s": 0,
            },
            id="single-connections-and-a-queue",
        ),
    ],
)
def test_inspect_config_derives_the_serving_limits(fleet_with, settings, derived):
    path = fleet_with(settings)

    assert inspect_config(load(path), path)["derived"] == derived


def test_inspect_config_resolves_artifact_paths_that_need_not_exist(
    fleet_with, tmp_path, monkeypatch
):
    root = tmp_path.resolve()
    monkeypatch.chdir(root)
    path = fleet_with({"profiles.path": "runs/p.json", "recovery.state_path": str(root / "s.json")})

    paths = inspect_config(load(path), path)["artifact_paths"]

    assert paths == {
        "profiles": str(root / "runs" / "p.json"),
        "state": str(root / "s.json"),
        "journal": str(root / "runs" / "journal.jsonl"),
    }
