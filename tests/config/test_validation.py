"""The cross-field and range rules that `load` and `validate` apply to a fleet."""

from __future__ import annotations

import re
from dataclasses import replace

import pytest

from narwhal.config.loading import load
from narwhal.config.validation import validate
from narwhal.serving.policy import ServingPolicy


def subject(field: str) -> str:
    """Match a problem about `field`, not one that only mentions it as the other side of a limit."""
    return rf"(?:^|[:;] ){re.escape(field)}\b"


def shared(
    group: str = "g0", gpu: str = "GPU-0", allowance: float = 1.0, memory: float = 0.4
) -> dict:
    """Return a `shared_device` entry."""
    return {
        "group": group,
        "gpu_uuid": gpu,
        "device_allowance": allowance,
        "gpu_memory_utilization": memory,
    }


def engines(*allocations: dict | None) -> list[dict]:
    """Return one decode engine entry per allocation, with that `shared_device` when given."""
    return [
        {"iid": f"e{n}", "url": f"http://e{n}:8000"}
        | ({"shared_device": allocation} if allocation else {})
        for n, allocation in enumerate(allocations)
    ]


@pytest.mark.parametrize(
    "field",
    [
        "slo.ttft_s",
        "slo.tpot_s",
        "controller.monitor_interval_s",
        "controller.thresholds.expand",
        "controller.reactive.window_s",
        "controller.reactive.utilization",
        "controller.reactive.demand_floor",
        "controller.reactive.step_s",
        "controller.reactive.evidence_span_s",
        "controller.reactive.evidence_max_span_s",
        "controller.reactive.decode_correction_min",
        "serving.request_timeout_s",
        "serving.prefill_timeout_s",
        "engine.chars_per_token",
        "engine.tokenize_timeout_s",
        "engine.pool_timeout_s",
        "engine.connect_timeout_s",
        "engine.health_timeout_s",
        "engine.first_token_timeout_s",
        "profiles.max_decode_fit_mape",
        "profiles.max_decode_cv_mape",
    ],
)
def test_load_rejects_zero_where_a_value_must_be_positive(fleet_with, field):
    with pytest.raises(ValueError, match=subject(field)):
        load(fleet_with({field: 0}))


NONNEGATIVE = [
    "slo.router_overhead_s",
    "controller.thresholds.shrink",
    "controller.thresholds.cooldown_s",
    "controller.thresholds.dwell_s",
    "controller.thresholds.flip_resident_guard",
    "controller.reactive.demand_rise_tolerance",
    "serving.admission_margin",
    "serving.graceful_timeout_s",
    "engine.decode_read_timeout_s",
    "recovery.failure_quarantine_s",
    "recovery.health.probation_penalty_s",
    "recovery.health.relative_band",
]


@pytest.mark.parametrize("field", [*NONNEGATIVE, "controller.reactive.movement_margin"])
def test_load_rejects_a_negative_value_where_zero_is_the_floor(fleet_with, field):
    with pytest.raises(ValueError, match=subject(field)):
        load(fleet_with({field: -1}))


def test_load_accepts_zero_for_every_value_whose_floor_is_zero(fleet_with):
    load(fleet_with(dict.fromkeys(NONNEGATIVE, 0)))


AT_LEAST_ONE = [
    "controller.monitor_failure_limit",
    "controller.flip_history",
    "controller.thresholds.sustained_intervals",
    "controller.reactive.confirmations",
    "controller.reactive.min_arrivals",
    "controller.reactive.evidence_min_arrivals",
    "controller.reactive.decode_correction_min_samples",
    "serving.max_connections",
    "recovery.eject_after",
    "recovery.readmit_every",
    "recovery.liveness_misses",
    "recovery.health.window_s",
    "recovery.health.min_samples",
    "recovery.health.probation_windows",
    "recovery.health.evict_windows",
    "recovery.health.recovery_windows",
    "controller.min_prefill",
    "controller.min_decode",
]


@pytest.mark.parametrize("field", AT_LEAST_ONE)
def test_load_rejects_zero_where_a_count_must_be_at_least_one(fleet_with, field):
    with pytest.raises(ValueError, match=subject(field)):
        load(fleet_with({field: 0}))


def test_load_accepts_one_for_every_count_whose_floor_is_one(fleet_with):
    load(fleet_with(dict.fromkeys(AT_LEAST_ONE, 1)))


@pytest.mark.parametrize(
    ("settings", "names"),
    [
        pytest.param(
            {"serving.prefill_timeout_s": 601},
            ("serving.prefill_timeout_s", "serving.request_timeout_s"),
            id="prefill-timeout",
        ),
        pytest.param(
            {"engine.first_token_timeout_s": 601},
            ("engine.first_token_timeout_s", "serving.request_timeout_s"),
            id="first-token-timeout",
        ),
        pytest.param(
            {"controller.reactive.evidence_span_s": 121},
            ("controller.reactive.evidence_span_s", "controller.reactive.evidence_max_span_s"),
            id="evidence-span",
        ),
        pytest.param(
            {"controller.reactive.evidence_max_span_s": 121},
            ("controller.reactive.evidence_max_span_s", "controller.reactive.window_s"),
            id="evidence-max-span",
        ),
        pytest.param(
            {"controller.reactive.decode_correction_min": 2.5},
            (
                "controller.reactive.decode_correction_min",
                "controller.reactive.decode_correction_max",
            ),
            id="decode-correction",
        ),
        pytest.param(
            {"recovery.health.probation_windows": 6},
            ("recovery.health.probation_windows", "recovery.health.evict_windows"),
            id="health-windows",
        ),
        pytest.param(
            {"profiles.max_decode_fit_mape": 0.06},
            ("profiles.max_decode_fit_mape", "controller.reactive.movement_margin"),
            id="fit-error",
        ),
        pytest.param(
            {"controller.thresholds.shrink": 1.0},
            ("controller.thresholds.shrink", "controller.thresholds.expand"),
            id="shrink-equals-expand",
        ),
        pytest.param(
            {"recovery.health.min_samples": 31},
            (
                "recovery.health.min_samples",
                "recovery.health.window_s",
                "controller.monitor_interval_s",
            ),
            id="min-samples-beyond-window",
        ),
    ],
)
def test_load_rejects_a_value_past_the_limit_another_field_sets(fleet_with, settings, names):
    with pytest.raises(ValueError, match=re.escape(names[0])) as excinfo:
        load(fleet_with(settings))
    for name in names[1:]:
        assert name in str(excinfo.value)


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param(
            {
                "serving.prefill_timeout_s": 600,
                "engine.first_token_timeout_s": 600,
                "controller.reactive.evidence_span_s": 120,
                "controller.reactive.decode_correction_min": 2.0,
                "recovery.health.probation_windows": 5,
            },
            id="pairs-at-equality",
        ),
        pytest.param({"recovery.health.min_samples": 30}, id="min-samples-at-window"),
        pytest.param({"controller.thresholds.panic_ratio": 1.0}, id="panic-ratio-one"),
        pytest.param({"controller.reactive.utilization": 1.0}, id="utilization-one"),
        pytest.param({"controller.reactive.decode_correction_alpha": 1.0}, id="alpha-one"),
    ],
)
def test_load_accepts_a_value_at_its_limit(fleet_with, settings):
    load(fleet_with(settings))


@pytest.mark.parametrize(
    "engine",
    [
        {"backend": "sglang"},
        {"backend": "trtllm", "connector": "nixl"},
        {"backend": "trtllm", "connector": "ucx"},
        {"backend": "llamacpp"},
    ],
    ids=["sglang", "trtllm-nixl", "trtllm-ucx", "llamacpp"],
)
def test_load_accepts_each_shipped_backend_and_connector(fleet_with, engine):
    load(fleet_with({f"engine.{key}": value for key, value in engine.items()}))


@pytest.mark.parametrize("backend", ["vllm", "trtllm", "llamacpp"])
def test_load_accepts_prefill_on_decode_where_engines_serve_either_leg(fleet_with, backend):
    load(fleet_with({"engine.backend": backend, "serving.prefill_on_decode": True}))


@pytest.mark.parametrize(
    ("settings", "name"),
    [
        pytest.param(
            {"serving.graceful_timeout_s": 1.5},
            "serving.graceful_timeout_s",
            id="graceful-fraction",
        ),
        pytest.param(
            {"controller.thresholds.panic_ratio": 0.5},
            "controller.thresholds.panic_ratio",
            id="panic-ratio-half",
        ),
        pytest.param(
            {"controller.thresholds.panic_ratio": -1},
            "controller.thresholds.panic_ratio",
            id="panic-ratio-negative",
        ),
        pytest.param(
            {"controller.reactive.utilization": 1.01},
            "controller.reactive.utilization",
            id="utilization-above-one",
        ),
        pytest.param(
            {"controller.reactive.movement_margin": 1.0},
            "controller.reactive.movement_margin",
            id="movement-margin-one",
        ),
        pytest.param(
            {"controller.reactive.decode_correction_alpha": 0},
            "controller.reactive.decode_correction_alpha",
            id="alpha-zero",
        ),
        pytest.param(
            {"controller.reactive.decode_correction_alpha": 1.5},
            "controller.reactive.decode_correction_alpha",
            id="alpha-above-one",
        ),
        pytest.param(
            {"recovery.health.drift_band": 1.0}, "recovery.health.drift_band", id="drift-band-one"
        ),
        pytest.param(
            {"engine.control_connections": -1},
            "engine.control_connections",
            id="control-connections",
        ),
        pytest.param({"slo.origin": "guessed"}, "slo.origin", id="slo-origin"),
        pytest.param({"serving.admission": "closed"}, "serving.admission", id="admission"),
        pytest.param(
            {"recovery.engine_restart_policy": "rolling"},
            "recovery.engine_restart_policy",
            id="restart-policy",
        ),
        pytest.param({"engine.backend": "nonesuch"}, "nonesuch", id="backend"),
        pytest.param({"engine.connector": "nonesuch"}, "nonesuch", id="connector"),
        pytest.param({"engine.dialect": "sglang"}, "sglang", id="dialect"),
        pytest.param(
            {"engine.backend": "sglang", "serving.prefill_on_decode": True},
            "serving.prefill_on_decode",
            id="sglang-prefill-on-decode",
        ),
        pytest.param(
            {"serving.queue_capacity": 2}, "serving.queue_capacity", id="queue-without-timeout"
        ),
        pytest.param({"serving.max_attempts": 4}, "serving.max_attempts", id="max-attempts"),
        pytest.param({"serving.retry_cap_s": 0.05}, "retry_cap_s", id="retry-delays"),
    ],
)
def test_load_rejects_a_value_outside_its_allowed_set(fleet_with, settings, name):
    with pytest.raises(ValueError, match=re.escape(name)):
        load(fleet_with(settings))


@pytest.mark.parametrize(
    ("count", "floors", "names"),
    [
        pytest.param(2, {"min_prefill": 2}, ("controller.min_prefill",), id="prefill-floor"),
        pytest.param(2, {"min_decode": 2}, ("controller.min_decode",), id="decode-floor"),
        pytest.param(
            3,
            {"min_prefill": 2, "min_decode": 2},
            ("controller.min_prefill", "controller.min_decode"),
            id="both-floors",
        ),
        pytest.param(1, {"min_prefill": 2}, ("controller.min_prefill",), id="one-engine"),
    ],
)
def test_load_rejects_role_floors_that_exceed_the_fleet(fleet, write_fleet, count, floors, names):
    fleet["engines"] = engines(*[None] * count)
    fleet["controller"] = floors

    with pytest.raises(ValueError, match=re.escape(names[0])) as excinfo:
        load(write_fleet(fleet))
    for name in names[1:]:
        assert name in str(excinfo.value)


def test_load_accepts_a_one_engine_fleet_with_both_floors_at_one(fleet, write_fleet):
    fleet["engines"] = engines(None)

    assert len(load(write_fleet(fleet)).engines) == 1


def test_load_rejects_a_whole_wave_restart_without_a_complete_contract(fleet_with):
    path = fleet_with(
        {"recovery.engine_restart_policy": "whole_wave", "engine_contract.engine_version": "1"}
    )

    with pytest.raises(ValueError, match=r"recovery\.engine_restart_policy.*engine_contract"):
        load(path)


def test_load_rejects_a_whole_wave_restart_without_liveness_sweeps(complete_fleet, fleet_with):
    with pytest.raises(ValueError, match=r"recovery\.liveness_every"):
        load(fleet_with({"recovery.liveness_every": 0}, base=complete_fleet))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("engine_contract.engine_version", ""),
        ("engine_contract.connector", ""),
        ("engine_contract.enforce_handshake_compat", False),
        ("engine_contract.image_digest", "sha256:abc"),
        ("engine_contract.image_digest", "sha256:" + "A" * 64),
        ("engine_contract.image_digest", "md5:" + "a" * 64),
        ("engine_contract.connector_version", -1),
        ("engine_contract.kv_heads", -1),
        ("engine_contract.head_size", -1),
        ("engine_contract.hidden_layers", -1),
    ],
)
def test_load_rejects_an_invalid_engine_contract_field(complete_fleet, fleet_with, field, value):
    with pytest.raises(ValueError, match=subject(field)):
        load(fleet_with({field: value}, base=complete_fleet))


@pytest.mark.parametrize(
    ("backend", "field", "value"),
    [
        ("sglang", "kv_role", "kv_both"),
        ("sglang", "connector_version", 1),
        ("sglang", "cross_layers_blocks", True),
        ("sglang", "enforce_handshake_compat", True),
        ("trtllm", "attention_backend", "TEST_ATTN"),
        ("llamacpp", "model_dtype", "bfloat16"),
    ],
)
def test_load_rejects_a_contract_field_the_backend_does_not_attest(
    fleet_with, backend, field, value
):
    path = fleet_with(
        {"engine.backend": backend, "engine_contract": {"engine_version": "1", field: value}}
    )

    with pytest.raises(ValueError, match=rf"engine_contract\.{field}\b.*{backend}"):
        load(path)


@pytest.mark.parametrize(
    ("hardware", "field"),
    [
        ({"accelerator": ""}, "hardware.accelerator"),
        ({"accelerators_per_engine": 0, "tensor_parallel": 0}, "hardware.accelerators_per_engine"),
        ({"tensor_parallel": 0}, "hardware.tensor_parallel"),
        ({"tensor_parallel": 4}, "hardware.tensor_parallel"),
    ],
    ids=["no-accelerator", "no-accelerators", "no-tensor-parallel", "tensor-parallel-too-wide"],
)
def test_load_rejects_an_impossible_hardware_layout(complete_fleet, fleet_with, hardware, field):
    settings = {f"hardware.{key}": value for key, value in hardware.items()}

    with pytest.raises(ValueError, match=subject(field)):
        load(fleet_with(settings, base=complete_fleet))


@pytest.mark.parametrize(
    ("allocation", "field"),
    [
        (shared(group=""), "group"),
        (shared(gpu=""), "gpu_uuid"),
        (shared(allowance=0), "device_allowance"),
        (shared(allowance=1.5), "device_allowance"),
        (shared(memory=0), "gpu_memory_utilization"),
        (shared(memory=1.5), "gpu_memory_utilization"),
    ],
    ids=[
        "group",
        "gpu",
        "allowance-zero",
        "allowance-above-one",
        "memory-zero",
        "memory-above-one",
    ],
)
def test_load_names_the_engine_whose_shared_device_entry_is_invalid(
    fleet, write_fleet, allocation, field
):
    fleet["engines"] = engines(shared(), allocation)

    with pytest.raises(ValueError, match=rf"e1: shared_device.*{field}"):
        load(write_fleet(fleet))


@pytest.mark.parametrize(
    "allocations",
    [
        pytest.param([shared(), shared(gpu="GPU-1")], id="different-gpu"),
        pytest.param([shared(), shared(allowance=0.9)], id="different-allowance"),
        pytest.param([shared()], id="one-engine"),
        pytest.param([shared(memory=0.1)] * 9, id="nine-engines"),
        pytest.param([shared(memory=0.6), shared(memory=0.5)], id="over-budget"),
    ],
)
def test_load_names_a_shared_device_group_that_cannot_share_its_gpu(
    fleet, write_fleet, allocations
):
    fleet["engines"] = engines(*allocations)

    with pytest.raises(ValueError, match="group g0"):
        load(write_fleet(fleet))


@pytest.mark.parametrize(
    "allocations",
    [
        pytest.param(
            [shared(allowance=0.3, memory=0.1), shared(allowance=0.3, memory=0.2)],
            id="sum-with-rounding",
        ),
        pytest.param([shared(memory=0.125)] * 8, id="eight-engines"),
        pytest.param([shared(memory=0.5), shared(group="g1", memory=0.5)] * 2, id="two-groups"),
    ],
)
def test_load_accepts_a_shared_device_group_within_its_budget(fleet, write_fleet, allocations):
    fleet["engines"] = engines(*allocations)

    load(write_fleet(fleet))


def test_validate_fills_a_zero_control_connection_count_from_the_engine_count(config):
    validate(config)

    assert config.control_connections == 4


def test_validate_names_the_source_and_every_broken_rule(config):
    broken = replace(config, admission="closed", eject_after=0)

    with pytest.raises(ValueError, match=r"^fleet\.json: ") as excinfo:
        broken.validate("fleet.json")
    assert "serving.admission" in str(excinfo.value)
    assert "recovery.eject_after" in str(excinfo.value)


def test_validate_rejects_a_serving_policy_built_in_code_that_breaks_its_rules(config):
    broken = replace(config, serving=ServingPolicy(max_attempts=0))

    with pytest.raises(ValueError, match=r"serving\.max_attempts"):
        validate(broken)
