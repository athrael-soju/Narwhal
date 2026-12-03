"""Tests for the first-token estimate and derived SLO targets."""

from __future__ import annotations

from dataclasses import replace

import pytest

from narwhal.deployment.capacity.feasibility import (
    HEADROOM,
    MissingField,
    ModelShape,
    estimate,
    named,
    settings,
    slo_targets,
)
from narwhal.profiling.model import nominal_profile
from narwhal.profiling.store import ProfileStore

CONFIG = {
    "num_hidden_layers": 32,
    "hidden_size": 4096,
    "num_attention_heads": 32,
    "num_key_value_heads": 8,
    "intermediate_size": 14336,
    "max_position_embeddings": 8192,
    "torch_dtype": "bfloat16",
}
# Two engines on two SSH hosts price KV over ucx_rdma. The estimate at 2048 tokens is 0.889 s.
ENV = {
    "NARWHAL_NODE_1_SSH": "a",
    "NARWHAL_NODE_2_SSH": "b",
    "NARWHAL_CALIBRATION_INPUT_TOKENS": "512,2048",
    "NARWHAL_TTFT_S": "2",
}


@pytest.mark.parametrize(
    ("config", "kv_bytes"),
    [
        pytest.param(CONFIG, 2 * 32 * 8 * 128 * 2, id="grouped-query"),
        pytest.param(CONFIG | {"torch_dtype": "float8_e4m3fn"}, 32 * 8 * 128 * 2, id="fp8"),
        pytest.param(
            CONFIG | {"kv_lora_rank": 512, "qk_rope_head_dim": 64}, 32 * 576 * 2, id="latent"
        ),
        pytest.param({"text_config": CONFIG}, 2 * 32 * 8 * 128 * 2, id="text-config"),
    ],
)
def test_model_shape_prices_the_kv_bytes_of_each_token(config, kv_bytes):
    assert ModelShape.of(config).kv_bytes_per_token == kv_bytes


def test_model_shape_names_the_field_a_configuration_lacks():
    config = {key: value for key, value in CONFIG.items() if key != "num_attention_heads"}

    with pytest.raises(MissingField) as caught:
        ModelShape.of(config)

    assert caught.value.field == "num_attention_heads"


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        pytest.param({}, ("ucx_rdma", 1, "network"), id="two-hosts"),
        pytest.param({"NARWHAL_NODE_2_SSH": "a"}, ("ucx_tcp", 1, "one host"), id="one-ssh-host"),
        pytest.param(
            {"NARWHAL_NODE_2_TRANSFER_TRANSPORT": "ucx_tcp", "NARWHAL_TENSOR_PARALLEL_SIZE": "4"},
            ("ucx_tcp", 4, "network"),
            id="any-tcp-engine",
        ),
        pytest.param(
            {"NARWHAL_GPU_IDS": "0,1", "NARWHAL_NODE_2_GPU_IDS": "2,3,4"},
            ("ucx_rdma", 2, "network"),
            id="fewest-gpus",
        ),
    ],
)
def test_settings_price_the_transport_gpus_and_path_the_variables_name(env, expected):
    found = settings(ENV | env)

    assert (found.transport, found.gpus, found.path) == expected


@pytest.mark.parametrize(
    ("ttft", "verdict"),
    [("2", "fits"), ("0.8", "close"), ("0.5", "exceeds")],
)
def test_estimate_compares_the_longest_length_with_the_target_and_its_margin(ttft, verdict):
    found = estimate(ModelShape.of(CONFIG), settings(ENV | {"NARWHAL_TTFT_S": ttft}))

    assert found.verdict == verdict
    assert found.data()["total_s"] == pytest.approx(0.889, abs=0.001)


@pytest.mark.parametrize(
    ("env", "term"),
    [
        pytest.param({}, "The prefill of 2048 tokens does not fit", id="prefill"),
        pytest.param(
            {"NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp", "NARWHAL_TENSOR_PARALLEL_SIZE": "8"},
            "The first-token deadline does not fit",
            id="deadline",
        ),
    ],
)
def test_an_exceeding_estimate_names_the_term_that_does_not_fit(env, term):
    found = estimate(ModelShape.of(CONFIG), settings(ENV | env | {"NARWHAL_TTFT_S": "0.5"}))

    assert found.verdict == "exceeds"
    assert term in found.message


def test_the_longest_fit_is_the_last_length_whose_estimate_fits():
    shape, found = ModelShape.of(CONFIG), settings(ENV | {"NARWHAL_TTFT_S": "0.8"})
    fit = estimate(shape, found).longest_fit

    assert estimate(shape, replace(found, lengths=(fit,))).verdict == "fits"
    assert estimate(shape, replace(found, lengths=(fit + 1,))).terms.total_s > 0.8


def test_estimate_without_a_target_derives_it_with_the_headroom():
    env = {key: value for key, value in ENV.items() if key != "NARWHAL_TTFT_S"}

    found = estimate(ModelShape.of(CONFIG), settings(env), lambda name: f"<{name}>")

    assert found.verdict == "derived"
    assert "<NARWHAL_TTFT_S> is not set" in found.message


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"NARWHAL_GPU_IDS": "0", "NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp"}, True),
        ({"NARWHAL_GPU_IDS": "0"}, False),
        ({"NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp"}, False),
    ],
    ids=["complete", "no-transport", "no-gpus"],
)
def test_named_requires_every_engines_gpus_and_transport(env, expected):
    assert named(ENV | env) is expected


FLEET = {
    "engines": [{"iid": "n1"}, {"iid": "n2"}],
    "engine": {"first_token_timeout_s": 1.0},
}
CALIBRATION = {"input_tokens": [100, 400]}


@pytest.fixture
def profiles(tmp_path):
    """Profile store for engines n1 and n2."""
    store = ProfileStore(tmp_path / "profiles.json")
    for iid, prefill, interval in (("n1", 0.001, 0.05), ("n2", 0.002, 0.02)):
        store.put(
            nominal_profile(
                iid,
                prefill_token_s=prefill,
                token_interval_s=interval,
                kv_capacity_tokens=1000,
                max_requests=4,
            )
        )
    return store.path


def test_slo_targets_derive_from_the_slowest_prefill_and_token_interval(profiles):
    targets = slo_targets(
        FLEET,
        ttft_s=None,
        tpot_s=None,
        router_overhead_s=0.1,
        calibration=CALIBRATION,
        profiles=profiles,
    )

    assert targets.origin == "derived"
    assert targets.basis["prefill_engine"] == "n2"
    assert targets.basis["decode_engine"] == "n1"
    assert targets.ttft_s == pytest.approx((1.0 + 400 * 0.002 + 0.1) * HEADROOM)
    assert targets.tpot_s == pytest.approx(0.05 * HEADROOM)
    assert "n1's token interval" in targets.text()


def test_slo_targets_keep_configured_targets(profiles):
    targets = slo_targets(
        FLEET, ttft_s=3.0, tpot_s=0.2, router_overhead_s=0.0, calibration={}, profiles=profiles
    )

    assert targets.evidence() == {
        "ttft_s": 3.0,
        "tpot_s": 0.2,
        "router_overhead_s": 0.0,
        "origin": "configured",
    }


@pytest.mark.parametrize(
    ("fleet", "options", "match"),
    [
        pytest.param(FLEET, {"ttft_s": 3.0}, "set both", id="one-target"),
        pytest.param({**FLEET, "engine": {}}, {}, "first-token deadline", id="no-deadline"),
        pytest.param(FLEET, {"calibration": {}}, "no input lengths", id="no-lengths"),
        pytest.param(
            {**FLEET, "engines": [{"iid": "n1"}, {"iid": "n9"}]},
            {},
            "no profile for n9",
            id="no-profile",
        ),
    ],
)
def test_slo_targets_refuse_inputs_they_cannot_derive_from(profiles, fleet, options, match):
    arguments = {"ttft_s": None, "tpot_s": None, "calibration": CALIBRATION} | options

    with pytest.raises(ValueError, match=match):
        slo_targets(fleet, router_overhead_s=0.0, profiles=profiles, **arguments)
