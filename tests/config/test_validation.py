"""Tests for the range, cross-field and backend rules of a fleet file."""

from __future__ import annotations

import re
from dataclasses import replace

import pytest

from narwhal.config.loading import load
from narwhal.config.validation import validate
from narwhal.serving.policy import ServingPolicy


def fields(section: str, *names: str) -> list[str]:
    """Dotted names of the fields of a section."""
    return [f"{section}.{name}" for name in names]


POSITIVE = [
    *fields("slo", "ttft_s", "tpot_s"),
    *fields("controller", "monitor_interval_s"),
    *fields("controller.thresholds", "expand"),
    *fields("controller.reactive", "window_s", "utilization", "demand_floor", "step_s"),
    *fields("controller.reactive", "evidence_span_s", "evidence_max_span_s"),
    *fields("controller.reactive", "decode_correction_min", "prefill_correction_min"),
    *fields("serving", "request_timeout_s", "prefill_timeout_s"),
    *fields("engine", "chars_per_token", "tokenize_timeout_s", "pool_timeout_s"),
    *fields("engine", "connect_timeout_s", "health_timeout_s", "first_token_timeout_s"),
    *fields("profiles", "max_decode_fit_mape", "max_decode_cv_mape"),
]
NONNEGATIVE = [
    *fields("slo", "router_overhead_s"),
    *fields("controller", "opening_prefill"),
    *fields("controller.thresholds", "shrink", "cooldown_s", "dwell_s", "flip_resident_guard"),
    *fields("controller.reactive", "demand_rise_tolerance"),
    *fields("serving", "admission_margin", "graceful_timeout_s"),
    *fields("engine", "decode_read_timeout_s"),
    *fields("serving", "media_min_pixels", "media_max_pixels"),
    *fields("recovery", "failure_quarantine_s", "liveness_every"),
    *fields("recovery.health", "probation_penalty_s", "relative_band"),
]
AT_LEAST_ONE = [
    *fields("controller", "monitor_failure_limit", "flip_history", "min_prefill", "min_decode"),
    *fields("controller.thresholds", "sustained_intervals"),
    *fields("controller.reactive", "confirmations", "min_arrivals", "evidence_min_arrivals"),
    *fields("controller.reactive", "decode_correction_min_samples"),
    *fields("controller.reactive", "prefill_correction_min_samples"),
    *fields("serving", "max_connections"),
    *fields("recovery", "eject_after", "readmit_every", "liveness_misses"),
    *fields("recovery.health", "window_s", "min_samples", "probation_windows"),
    *fields("recovery.health", "evict_windows", "recovery_windows"),
]


def subject(field: str) -> str:
    """Pattern that matches a problem about a field."""
    return rf"(?:^|[:;] ){re.escape(field)}\b"


def shared(group="g0", gpu="GPU-0", allowance=1.0, memory=0.4) -> dict:
    """Shared device allocation of an engine."""
    entry = {"group": group, "gpu_uuid": gpu, "device_allowance": allowance}
    return entry | {"gpu_memory_utilization": memory}


def engines(*allocations: dict | None) -> list[dict]:
    """Engine entries, one for each allocation."""
    return [
        {"iid": f"e{n}", "url": f"http://e{n}:8000"} | ({"shared_device": a} if a else {})
        for n, a in enumerate(allocations)
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        *((field, 0) for field in [*POSITIVE, *AT_LEAST_ONE]),
        *((field, -1) for field in [*NONNEGATIVE, "controller.reactive.movement_margin"]),
        ("serving.graceful_timeout_s", 1.5),
        ("controller.thresholds.panic_ratio", 0.5),
        ("controller.reactive.utilization", 1.01),
        ("controller.reactive.movement_margin", 1.0),
        ("controller.reactive.decode_correction_alpha", 0),
        ("controller.reactive.decode_correction_alpha", 1.5),
        ("controller.reactive.prefill_correction_alpha", 0),
        ("controller.reactive.prefill_correction_alpha", 1.5),
        ("recovery.health.drift_band", 1.0),
        ("engine.control_connections", -1),
        ("slo.origin", "guessed"),
        ("serving.admission", "closed"),
        ("serving.max_attempts", 4),
        ("recovery.engine_restart_policy", "rolling"),
        ("engine_contract.engine_version", ""),
        ("engine_contract.connector", ""),
        ("engine_contract.enforce_handshake_compat", False),
        ("engine_contract.enforce_handshake_compat", None),
        ("engine_contract.image_digest", "sha256:abc"),
        ("engine_contract.image_digest", "md5:" + "a" * 64),
        ("engine_contract.kv_heads", -1),
        ("hardware.accelerator", ""),
        ("hardware.accelerators_per_engine", 0),
        ("hardware.tensor_parallel", 0),
        ("hardware.tensor_parallel", 4),
    ],
)
def test_load_rejects_a_value_outside_its_range(complete_fleet, fleet_with, field, value):
    with pytest.raises(ValueError, match=subject(field)):
        load(fleet_with({field: value}, base=complete_fleet))


@pytest.mark.parametrize(
    ("field", "value", "limit"),
    [
        ("serving.prefill_timeout_s", 601, "serving.request_timeout_s"),
        ("engine.first_token_timeout_s", 601, "serving.request_timeout_s"),
        ("controller.reactive.evidence_span_s", 121, "evidence_max_span_s"),
        ("controller.reactive.evidence_max_span_s", 121, "controller.reactive.window_s"),
        ("controller.reactive.decode_correction_min", 2.5, "decode_correction_max"),
        ("controller.reactive.prefill_correction_min", 2.5, "prefill_correction_max"),
        ("recovery.health.probation_windows", 6, "recovery.health.evict_windows"),
        ("profiles.max_decode_fit_mape", 0.06, "controller.reactive.movement_margin"),
        ("controller.thresholds.shrink", 1.0, "controller.thresholds.expand"),
        ("recovery.health.min_samples", 31, "controller.monitor_interval_s"),
    ],
)
def test_load_rejects_a_value_past_the_limit_another_field_sets(fleet_with, field, value, limit):
    with pytest.raises(ValueError, match=re.escape(field)) as excinfo:
        load(fleet_with({field: value}))
    assert limit in str(excinfo.value)


@pytest.mark.parametrize(
    ("settings", "problem"),
    [
        ({"engine.backend": "nonesuch"}, "'nonesuch'"),
        ({"engine.connector": "nonesuch"}, "'nonesuch'"),
        ({"engine.dialect": "sglang"}, "'sglang'"),
        ({"engine.backend": "sglang", "serving.prefill_on_decode": True}, "prefill_on_decode"),
        ({"engine.backend": "sglang", "serving.media_domains": ["a.example"]}, "SGLang engines"),
        ({"serving.retry_cap_s": 0.05}, "retry_cap_s"),
        ({"serving.queue_capacity": 2}, "serving.queue_capacity"),
        (
            {"serving.media_min_pixels": 100, "serving.media_max_pixels": 99},
            "serving.media_max_pixels 99 is below serving.media_min_pixels 100",
        ),
        (
            {"recovery.engine_restart_policy": "whole_wave", "engine_contract.engine_version": "1"},
            r"recovery\.engine_restart_policy.*engine_contract",
        ),
        (
            {"recovery.engine_restart_policy": "whole_wave", "recovery.liveness_every": 0},
            r"recovery\.liveness_every",
        ),
    ],
    ids=[
        *["backend", "connector", "dialect", "sglang-prefill-on-decode", "sglang-media"],
        "retry-delays",
        "queue-without-timeout",
        "media-pixel-limits",
        *["whole-wave-incomplete-contract", "whole-wave-no-liveness"],
    ],
)
def test_load_rejects_a_combination_the_backend_or_policy_cannot_run(fleet_with, settings, problem):
    with pytest.raises(ValueError, match=problem):
        load(fleet_with(settings))


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param(
            {**dict.fromkeys(NONNEGATIVE, 0), **dict.fromkeys(AT_LEAST_ONE, 1)}, id="floors"
        ),
        pytest.param(
            {
                "serving.prefill_timeout_s": 600,
                "engine.first_token_timeout_s": 600,
                "controller.reactive.evidence_span_s": 120,
                "controller.reactive.decode_correction_min": 2.0,
                "controller.reactive.decode_correction_alpha": 1.0,
                "controller.reactive.prefill_correction_min": 2.0,
                "controller.reactive.prefill_correction_alpha": 1.0,
                "controller.reactive.utilization": 1.0,
                "controller.thresholds.panic_ratio": 1.0,
                "recovery.health.probation_windows": 5,
                "recovery.health.min_samples": 30,
            },
            id="limits",
        ),
        pytest.param({"engine.backend": "trtllm", "serving.prefill_on_decode": True}, id="trtllm"),
        pytest.param({"engine.backend": "llamacpp", "serving.prefill_on_decode": True}, id="llama"),
        pytest.param({"engines": engines(None)}, id="one-engine"),
        pytest.param({"engines": engines(*[shared(memory=0.125)] * 8)}, id="shared-eight"),
        pytest.param(
            {"engines": engines(*(shared(allowance=0.3, memory=m) for m in (0.1, 0.2)))},
            id="shared-sum-with-rounding",
        ),
        pytest.param(
            {"engines": engines(*[shared(memory=0.5), shared(group="g1", memory=0.5)] * 2)},
            id="shared-two-groups",
        ),
    ],
)
def test_load_accepts_a_fleet_at_the_limit_of_each_rule(fleet_with, settings):
    load(fleet_with(settings))


@pytest.mark.parametrize(
    ("count", "prefill", "decode", "named"),
    [(2, 2, 1, "prefill"), (2, 1, 2, "decode"), (3, 2, 2, "prefill.*decode"), (1, 2, 1, "prefill")],
    ids=["prefill-floor", "decode-floor", "both-floors", "one-engine"],
)
def test_load_rejects_role_floors_that_exceed_the_fleet(fleet_with, count, prefill, decode, named):
    floors = {"controller.min_prefill": prefill, "controller.min_decode": decode}

    with pytest.raises(ValueError, match=rf"controller\.min_{named}"):
        load(fleet_with({"engines": engines(*[None] * count), **floors}))


@pytest.mark.parametrize(
    ("backend", "field", "value"),
    [
        ("sglang", "kv_role", "kv_both"),
        ("sglang", "enforce_handshake_compat", True),
        ("trtllm", "attention_backend", "TEST_ATTN"),
        ("llamacpp", "model_dtype", "bfloat16"),
    ],
)
def test_load_rejects_a_contract_field_the_backend_does_not_attest(
    fleet_with, backend, field, value
):
    contract = {"engine_version": "1", field: value}

    with pytest.raises(ValueError, match=rf"engine_contract\.{field}\b.*{backend}"):
        load(fleet_with({"engine.backend": backend, "engine_contract": contract}))


@pytest.mark.parametrize(
    ("allocations", "problem"),
    [
        ([shared(), shared(group="")], "e1: shared_device.*group"),
        ([shared(), shared(gpu="")], "e1: shared_device.*gpu_uuid"),
        ([shared(), shared(allowance=0)], "e1: shared_device.*device_allowance"),
        ([shared(), shared(memory=1.5)], "e1: shared_device.*gpu_memory_utilization"),
        ([shared(), shared(gpu="GPU-1")], "group g0"),
        ([shared(), shared(allowance=0.9)], "group g0"),
        ([shared()], "group g0"),
        ([shared(memory=0.1)] * 9, "group g0"),
        ([shared(memory=0.6), shared(memory=0.5)], "group g0"),
    ],
    ids=[
        *["group", "gpu", "allowance-zero", "memory-above-one", "different-gpu"],
        *["different-allowance", "one-engine-group", "nine-engine-group", "over-budget"],
    ],
)
def test_load_names_the_engine_or_group_of_an_invalid_shared_device(
    fleet_with, allocations, problem
):
    with pytest.raises(ValueError, match=problem):
        load(fleet_with({"engines": engines(*allocations)}))


def test_validate_names_the_source_and_every_broken_rule(config):
    broken = replace(config, admission="closed", eject_after=0)

    with pytest.raises(ValueError, match=r"^fleet\.json: ") as excinfo:
        broken.validate("fleet.json")
    assert "serving.admission" in str(excinfo.value)
    assert "recovery.eject_after" in str(excinfo.value)


@pytest.mark.parametrize("value", [1.5, True], ids=["fraction", "boolean"])
def test_validate_rejects_non_integer_opening_prefill(config, value):
    with pytest.raises(
        ValueError, match=re.escape("controller.opening_prefill must be an integer")
    ):
        replace(config, opening_prefill=value).validate("fleet.json")


def test_validate_rejects_a_serving_policy_built_in_code_that_breaks_its_rules(config):
    with pytest.raises(ValueError, match=r"serving\.max_attempts"):
        validate(replace(config, serving=ServingPolicy(max_attempts=0)))
