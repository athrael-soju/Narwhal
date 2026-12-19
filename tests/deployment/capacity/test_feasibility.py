"""Tests for the first-token budget estimate and the derived SLO targets."""

from __future__ import annotations

from dataclasses import replace

import pytest

from narwhal.deployment.capacity.feasibility import (
    HEADROOM,
    ONE_HOST_NVLINK,
    ONE_HOST_TCP,
    PREFILL_FLOPS_PER_GPU,
    TRANSFER,
    Measured,
    MissingField,
    ModelShape,
    calibrated,
    declares_eight_bit_kv,
    estimate,
    kv_width,
    longest_fit,
    named,
    settings,
    slo_targets,
    terms,
)
from narwhal.deployment.launch_engine.plan import MAX_DISCOVERED_CONTEXT
from narwhal.profiling.calibration import CANDIDATE_PAD_S, MIN_OUTPUT_TOKENS, P99_FACTOR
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
        pytest.param(
            CONFIG | {"torch_dtype": "float8_e4m3fn"}, 2 * 32 * 8 * 128 * 2, id="fp8-checkpoint"
        ),
        pytest.param(
            CONFIG | {"kv_lora_rank": 512, "qk_rope_head_dim": 64}, 32 * 576 * 2, id="latent"
        ),
        pytest.param({"text_config": CONFIG}, 2 * 32 * 8 * 128 * 2, id="text-config"),
    ],
)
def test_model_shape_prices_the_kv_bytes_of_each_token(config, kv_bytes):
    assert ModelShape.of(config).kv_bytes_per_token == kv_bytes


# Four layers of 2 KV heads of 64 dimensions in bfloat16: 512 bytes of KV per token and layer.
SMALL = {
    "num_hidden_layers": 4,
    "hidden_size": 256,
    "num_attention_heads": 4,
    "num_key_value_heads": 2,
    "head_dim": 64,
    "intermediate_size": 512,
    "max_position_embeddings": 8192,
    "torch_dtype": "bfloat16",
}
LATENT = {"kv_lora_rank": 32, "qk_rope_head_dim": 16}
DELTA_NET = {
    "linear_num_key_heads": 2,
    "linear_num_value_heads": 4,
    "linear_key_head_dim": 16,
    "linear_value_head_dim": 8,
    "linear_conv_kernel_dim": 4,
}
# fp32 state 4 * 16 * 8 * 4 plus bfloat16 convolution (2 * 2 * 16 + 4 * 8) * 3 * 2.
DELTA_NET_STATE = 2048 + 576


@pytest.mark.parametrize(
    ("config", "per_token", "windows", "fixed"),
    [
        pytest.param(SMALL, 4 * 512, (), 0, id="full-attention"),
        pytest.param(SMALL | LATENT, 4 * 48 * 2, (), 0, id="latent"),
        pytest.param(
            SMALL | LATENT | {"index_head_dim": 128},
            # fp8 index keys of 128 bytes with one fp32 scale.
            4 * (48 * 2 + 128 + 4),
            (),
            0,
            id="index-keys",
        ),
        pytest.param(
            SMALL | DELTA_NET | {"full_attention_interval": 2},
            2 * 512,
            (),
            2 * DELTA_NET_STATE,
            id="linear-attention-interval",
        ),
        pytest.param(
            SMALL
            | DELTA_NET
            | {"layer_types": ["linear_attention"] * 3 + ["full_attention"]}
            | {"mamba_ssm_dtype": "float32"},
            512,
            (),
            3 * DELTA_NET_STATE,
            id="linear-attention-layer-types",
        ),
        pytest.param(
            SMALL
            | LATENT
            | {
                "linear_attn_config": {
                    "full_attn_layers": [2, 4],
                    "kda_layers": [1, 3],
                    "num_heads": 2,
                    "head_dim": 8,
                    "short_conv_kernel_size": 4,
                }
            },
            2 * 48 * 2,
            (),
            # fp32 state 2 * 8 * 8 * 4 plus bfloat16 convolution of q, k and v 3 * 2 * 8 * 3 * 2.
            2 * (512 + 288),
            id="delta-attention-config",
        ),
        pytest.param(
            SMALL | {"sliding_window": 16, "sliding_window_pattern": 2},
            2 * 512,
            ((16, 512),) * 2,
            0,
            id="sliding-window-pattern",
        ),
        pytest.param(
            SMALL
            | {"sliding_window": 16, "layer_types": ["sliding_attention", "full_attention"] * 2},
            2 * 512,
            ((16, 512),) * 2,
            0,
            id="sliding-window-layer-types",
        ),
        pytest.param(
            SMALL
            | {
                "hybrid_override_pattern": "M*-M",
                "mamba_num_heads": 4,
                "mamba_head_dim": 8,
                "ssm_state_size": 16,
                "n_groups": 2,
                "conv_kernel": 4,
                "mamba_ssm_cache_dtype": "float32",
            },
            512,
            (),
            # fp32 state 4 * 8 * 16 * 4 plus bfloat16 convolution (4 * 8 + 2 * 2 * 16) * 3 * 2.
            2 * (2048 + 576),
            id="mamba-pattern",
        ),
        pytest.param(
            SMALL
            | {
                "layers_block_type": ["mamba", "attention", "mamba", "mamba"],
                "mamba_n_heads": 4,
                "mamba_d_head": 8,
                "mamba_d_state": 16,
                "mamba_d_conv": 4,
            },
            512,
            (),
            # fp32 state 4 * 8 * 16 * 4 plus bfloat16 convolution (4 * 8 + 2 * 16) * 3 * 2.
            3 * (2048 + 384),
            id="mamba-block-types",
        ),
        pytest.param(
            SMALL
            | {
                "num_key_value_heads": 1,
                "head_dim": 32,
                "sliding_window": 8,
                "index_head_dim": 16,
                "compress_ratios": [0, 4, 128, 4, 0],
            },
            # Entries of 32 * 2 bytes, one per ratio tokens, with bfloat16 index keys of 16 * 2
            # bytes in the layers of ratio 4.
            2 * (64 + 32) / 4 + 64 / 128,
            ((8, 64),) * 4,
            0,
            id="compressed",
        ),
    ],
)
def test_model_shape_counts_the_kv_of_each_layer_kind(config, per_token, windows, fixed):
    shape = ModelShape.of(config)

    assert (shape.kv_bytes_per_token, shape.windows, shape.kv_fixed_bytes) == (
        per_token,
        windows,
        fixed,
    )
    assert not shape.every_layer


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"sliding_window": 16}, id="window-without-pattern"),
        pytest.param({"attention_chunk_size": 64}, id="chunked-attention"),
        pytest.param({"attention_window_size": 16}, id="attention-window"),
        pytest.param({"attn_layer_period": 2}, id="attention-layer-period"),
        pytest.param({"layer_types": ["full_attention"] * 3}, id="short-list"),
        pytest.param({"layer_types": ["sliding_attention"] * 4}, id="window-without-size"),
        pytest.param({"compress_ratios": [4, 4, 4, 4]}, id="ratios-without-window"),
        pytest.param({"layer_types": ["full_attention", "cross_attention"] * 2}, id="other-kind"),
        pytest.param({"layer_types": ["chunked_attention"] * 4}, id="chunk-without-size"),
    ],
)
def test_an_unread_layout_without_state_counts_every_layer_as_an_upper_bound(fields):
    shape = ModelShape.of(SMALL | fields)

    assert (shape.kv_bytes_per_token, shape.kv_fixed_bytes) == (4 * 512, 0)
    assert (shape.full_layers, shape.windows) == (4, ())
    assert (shape.every_layer, shape.states_left_out) == (True, False)


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"mamba_d_state": 16, "attn_layer_indices": None}, id="parallel-mamba"),
        pytest.param({"attn_type_list": [0, 1, 0, 1]}, id="attention-type-list"),
        pytest.param({"layer_types": ["full_attention", "conv"] * 2}, id="convolution-kind"),
        pytest.param({"sliding_window": 16, "mb_per_layer": 2}, id="mamba-per-layer"),
        pytest.param({"full_attention_interval": 2}, id="interval-without-state"),
        pytest.param(
            {"block_types": ["recurrent", "attention"], "lru_width": 256},
            id="recurrent-blocks",
        ),
        pytest.param(
            {"linear_attn_config": {"full_attn_layers": [1, 2], "kda_layers": [3]}},
            id="layers-missing-from-config",
        ),
    ],
)
def test_an_unread_layout_with_recurrent_layers_leaves_out_their_state(fields):
    shape = ModelShape.of(SMALL | fields)

    assert (shape.kv_bytes_per_token, shape.kv_fixed_bytes) == (4 * 512, 0)
    assert (shape.every_layer, shape.states_left_out) == (True, True)


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"sliding_window": 16, "use_sliding_window": False}, id="window-unused"),
        pytest.param({"attn_type_list": [1, 1, 1, 1]}, id="every-type-full"),
        pytest.param({"layer_types": ["full_attention"] * 4}, id="full-layer-types"),
    ],
)
def test_a_full_attention_layout_is_exact(fields):
    shape = ModelShape.of(SMALL | fields)

    assert (shape.kv_bytes_per_token, shape.every_layer) == (4 * 512, False)


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"sliding_window": 16, "swa_num_key_value_heads": 4}, id="window"),
        pytest.param({"swa_num_key_value_heads": 4}, id="window-heads-only"),
    ],
)
def test_an_unread_layout_counts_the_most_kv_heads_of_any_layer_kind(fields):
    shape = ModelShape.of(SMALL | fields)

    assert (shape.kv_bytes_per_token, shape.every_layer) == (4 * 2 * 4 * 64 * 2, True)
    assert not shape.states_left_out


def test_an_unread_layout_counts_the_index_keys_of_every_layer():
    shape = ModelShape.of(SMALL | {"index_head_dim": 128, "attention_window_size": 4})

    assert (shape.kv_bytes_per_token, shape.every_layer) == (4 * (512 + 128 + 4), True)


def test_a_sliding_window_layer_has_its_own_kv_heads_and_width():
    fields = {"sliding_window": 16, "sliding_window_pattern": 2}
    shape = ModelShape.of(SMALL | fields | {"swa_num_key_value_heads": 4, "swa_head_dim": 32})

    assert (shape.kv_bytes_per_token, shape.windows) == (2 * 512, ((16, 2 * 4 * 32 * 2),) * 2)


@pytest.mark.parametrize(
    ("fields", "per_token", "windows"),
    [
        pytest.param(
            {
                "attention_chunk_size": 32,
                "layer_types": ["chunked_attention", "full_attention"] * 2,
            },
            2 * 512,
            ((32, 512),) * 2,
            id="chunked-attention",
        ),
        pytest.param(
            {
                "sliding_window": 16,
                "layer_types": ["sliding_attention", "full_attention"] * 2,
                "num_kv_shared_layers": 2,
            },
            512,
            ((16, 512), (16, 0)),
            id="shared-kv-layers",
        ),
    ],
)
def test_model_shape_reads_chunks_and_shared_layers(fields, per_token, windows):
    shape = ModelShape.of(SMALL | fields)

    assert (shape.kv_bytes_per_token, shape.windows, shape.full_layers) == (
        per_token,
        windows,
        2,
    )


# Attention weights 2 * 256 * 4 * 64 + 2 * 256 * 2 * 64 of each attention block.
ATTENTION = 196608
LONGCAT = {"ffn_hidden_size": 8192, "moe_topk": 2, "expert_ffn_hidden_size": 32}
# Four decoder layers, each of two attention blocks, two dense MLPs of 8192 and two experts of 32.
LONGCAT_ACTIVE = 4 * (2 * ATTENTION + 3 * 256 * (2 * 8192 + 2 * 32))


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"num_layers": 4, "architectures": ["LongcatFlashForCausalLM"]}, id="flash"),
        pytest.param({"num_layers": 4, "architectures": ["LongcatCausalLM"]}, id="causal"),
        pytest.param({"num_layers": 4, "model_type": "longcat_flash"}, id="model-type"),
        pytest.param(
            {"num_layers": 4, "num_hidden_layers": 8, "model_type": "longcat_flash"},
            id="counted-blocks",
        ),
        pytest.param(
            {"num_hidden_layers": 8, "architectures": ["LongcatFlashForCausalLM"]},
            id="counted-blocks-only",
        ),
    ],
)
def test_a_longcat_decoder_layer_counts_two_attention_blocks(fields):
    config = {key: value for key, value in SMALL.items() if key != "num_hidden_layers"}

    shape = ModelShape.of(config | LATENT | LONGCAT | fields)

    assert (shape.kv_bytes_per_token, shape.full_layers) == (8 * 48 * 2, 8)
    assert shape.active_parameters == LONGCAT_ACTIVE


@pytest.mark.parametrize(
    ("tokens", "window_bytes"),
    [pytest.param(10, 2 * 10 * 512, id="shorter"), pytest.param(100, 2 * 16 * 512, id="longer")],
)
def test_a_window_holds_the_tokens_of_a_prompt_up_to_its_size(tokens, window_bytes):
    shape = ModelShape.of(SMALL | {"sliding_window": 16, "sliding_window_pattern": 2})

    assert shape.kv_bytes(tokens) == tokens * 2 * 512 + window_bytes


def test_prefill_attends_every_token_only_in_the_layers_that_keep_them():
    shape = ModelShape.of(SMALL | {"sliding_window": 16, "sliding_window_pattern": 2})
    every = ModelShape.of(SMALL)
    attended = 2 * 100 + 2 * 16

    assert shape.full_layers == 2
    assert shape.prefill_s(100, 1) == pytest.approx(
        100 * (2 * every.active_parameters + 2 * 4 * 64 * attended) / PREFILL_FLOPS_PER_GPU
    )


def test_prefill_of_a_recurrent_layer_has_no_attention_term():
    shape = ModelShape.of(SMALL | DELTA_NET | {"layer_types": ["linear_attention"] * 4})

    assert shape.prefill_s(100, 1) == pytest.approx(
        100 * 2 * shape.active_parameters / PREFILL_FLOPS_PER_GPU
    )


def test_the_first_token_term_adds_the_fixed_bytes_to_the_bytes_of_each_token():
    shape = ModelShape.of(SMALL | DELTA_NET | {"full_attention_interval": 2})
    found = settings(ENV)
    delay, rate = found.transfer()

    deadline = terms(shape, found, 1000).deadline_s

    first_token = delay + (1000 * 2 * 512 + 2 * DELTA_NET_STATE) / rate
    assert deadline == pytest.approx(P99_FACTOR * first_token + CANDIDATE_PAD_S)


@pytest.mark.parametrize(
    ("launch", "width"),
    [
        pytest.param({}, 2, id="auto"),
        pytest.param({"NARWHAL_KV_CACHE_DTYPE": "fp8"}, 1, id="fp8"),
        pytest.param({"NARWHAL_KV_CACHE_DTYPE": "fp8_e4m3"}, 1, id="fp8-e4m3"),
    ],
)
def test_kv_width_reads_launch_kv_cache_dtype(launch, width):
    assert kv_width(ENV | launch) == width


@pytest.mark.parametrize(
    "fields",
    [
        {},
        LATENT,
        {"sliding_window": 16, "sliding_window_pattern": 2},
        {"swa_num_key_value_heads": 4},
    ],
    ids=["full-attention", "latent", "sliding-window", "unread-layout"],
)
def test_fp8_kv_cache_halves_prompt_kv_bytes(fields):
    auto = ModelShape.of(SMALL | fields, kv_width(ENV))
    fp8 = ModelShape.of(SMALL | fields, kv_width(ENV | {"NARWHAL_KV_CACHE_DTYPE": "fp8"}))

    assert fp8.kv_bytes(1000) == auto.kv_bytes(1000) / 2


def test_fp8_kv_cache_keeps_index_keys_at_model_width():
    fields = {"sliding_window": 8, "index_head_dim": 16, "compress_ratios": [0, 4, 128, 4]}

    shape = ModelShape.of(SMALL | fields, 1)

    # Entries of 64 * 1 bytes and bfloat16 index keys of 16 * 2 bytes in the layers of ratio 4.
    assert (shape.kv_bytes_per_token, shape.windows) == (
        2 * (64 + 32) / 4 + 64 / 128,
        ((8, 64),) * 4,
    )


@pytest.mark.parametrize(
    ("quantization", "declared"),
    [
        ({"kv_cache_quant_algo": "fp8"}, True),
        ({"kv_cache_scheme": {"num_bits": 4, "type": "float"}}, False),
        ({"quant_method": "fp8", "kv_cache_scheme": "static"}, True),
        ("fp8", False),
    ],
    ids=["lower-case-algo", "four-bit-scheme", "static-scheme", "not-a-mapping"],
)
def test_declares_eight_bit_kv(quantization, declared):
    assert declares_eight_bit_kv({"quantization_config": quantization}) is declared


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
        pytest.param({"NARWHAL_GPUS_PER_ENGINE": "8"}, ("ucx_rdma", 8, "network"), id="per-engine"),
    ],
)
def test_settings_price_the_transport_gpus_and_path_the_variables_name(env, expected):
    found = settings(ENV | env)

    assert (found.transport, found.gpus, found.path) == expected


def test_settings_of_a_fleet_without_named_engines_use_its_fleet_wide_values():
    env = {name: value for name, value in ENV.items() if "_NODE_" not in name}

    found = settings(
        env | {"NARWHAL_GPUS_PER_ENGINE": "8", "NARWHAL_TRANSFER_TRANSPORT": "ucx_rdma"}
    )

    assert (found.transport, found.gpus) == ("ucx_rdma", 8)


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


ONE_HOST_ENV = ENV | {"NARWHAL_NODE_2_SSH": "a"}


def calibration(*groups: tuple[int, int, float]) -> dict:
    """Calibration payload built from (target_tokens, max_input_tokens, deadline_s) tuples."""
    return {
        "groups": [
            {
                "target_input_tokens": target,
                "actual_input_tokens_max": tokens,
                "candidate_deadline_s": candidate,
            }
            for target, tokens, candidate in groups
        ]
    }


def test_calibrated_term_covers_candidate_deadlines_and_meets_one():
    shape = ModelShape.of(CONFIG)
    document = calibration(
        (256, 256, 0.62),
        (256, 256, 0.58),
        (1024, 1030, 0.60),
        (2048, 2040, 0.71),
        (2048, 2047, 0.66),
    )

    measured = calibrated(shape, document, (512, 2048))

    assert measured is not None
    assert measured.tokens == 2048
    gaps = [
        P99_FACTOR * (measured.fixed_s + shape.kv_bytes(tokens) / measured.bytes_per_s)
        + CANDIDATE_PAD_S
        - candidate
        for _, tokens, candidate in [(256, 256, 0.62), (1024, 1030, 0.60), (2048, 2047, 0.71)]
    ]
    assert min(gaps) == pytest.approx(0, abs=1e-12)
    assert all(gap >= -1e-12 for gap in gaps)


def test_calibrated_term_pairs_each_length_with_its_longest_input():
    shape = ModelShape.of(CONFIG)
    document = calibration((256, 256, 0.6), (2048, 2047, 0.9), (2048, 2040, 0.6))

    measured = calibrated(shape, document, (2048,))

    assert measured is not None
    for tokens, candidate in [(256, 0.6), (2047, 0.9)]:
        priced = measured.fixed_s + shape.kv_bytes(tokens) / measured.bytes_per_s
        assert P99_FACTOR * priced + CANDIDATE_PAD_S == pytest.approx(candidate)


def test_calibrated_term_keeps_its_fixed_delay_at_or_above_zero():
    measured = calibrated(
        ModelShape.of(CONFIG), calibration((256, 256, 0.5), (2048, 2048, 0.9)), (2048,)
    )

    assert measured is not None
    assert measured.fixed_s == 0


@pytest.mark.parametrize(
    "document",
    [
        calibration((256, 256, 0.74), (2048, 2048, 0.62)),
        calibration((256, 2048, 0.74), (2048, 2048, 0.62)),
    ],
    ids=["falling", "same-input"],
)
def test_calibrated_term_without_a_rise_is_the_largest_first_token_time(document):
    measured = calibrated(ModelShape.of(CONFIG), document, (2048,))

    assert measured is not None
    assert measured.fixed_s == pytest.approx((0.74 - CANDIDATE_PAD_S) / P99_FACTOR)
    assert measured.bytes_per_s == float("inf")


@pytest.mark.parametrize(
    "document",
    [
        calibration((2048, 2048, 0.7)),
        calibration((256, 256, 0.6), (1024, 1024, 0.7)),
        calibration((256, 256, 0.6), (2048, None, 0.7)),
        calibration((256, 256, 0.6), (None, 2048, 0.7)),
        calibration((256, 256, 0.6), (2048, 2048, float("nan"))),
        calibration((256, 256, 0.6), (2048, 2048, 1e308)),
        {"groups": [None]},
    ],
    ids=["one-length", "short", "unsized", "untargeted", "no-candidate", "overflow", "malformed"],
)
def test_calibrated_term_refuses_unpriceable_calibration(document):
    assert calibrated(ModelShape.of(CONFIG), document, (512, 2048)) is None


def test_one_host_estimate_prices_the_measured_term_up_to_its_longest_length():
    shape = ModelShape.of(CONFIG)
    found = settings(ONE_HOST_ENV | {"NARWHAL_TTFT_S": "60"})
    measured = calibrated(shape, calibration((256, 256, 0.6), (4096, 4096, 0.7)), found.lengths)

    with_term = replace(found, measured=measured)

    assert found.transfer() == ONE_HOST_TCP
    assert with_term.transfer() == (measured.fixed_s, measured.bytes_per_s)
    assert longest_fit(shape, with_term) == 4096
    assert longest_fit(shape, found) == shape.context - MIN_OUTPUT_TOKENS


@pytest.mark.parametrize(
    ("env", "measured", "nvlink", "path"),
    [
        pytest.param(
            ONE_HOST_ENV,
            False,
            False,
            "moves between the GPUs of one host before the first token, at the default 3 GB/s",
            id="one-host",
        ),
        pytest.param(
            ONE_HOST_ENV,
            False,
            True,
            "moves between the GPUs of one host over NVLink before the first token, at the "
            "default 12 GB/s",
            id="one-nvlink-host",
        ),
        pytest.param(
            ONE_HOST_ENV,
            True,
            True,
            "moves between the GPUs of one host before the first token, with the delay and rate "
            "that narwhal fits to the run's first-token calibration",
            id="one-host-measured",
        ),
        pytest.param(
            ONE_HOST_ENV | {"NARWHAL_TRANSFER_TRANSPORT": "ucx_rdma"},
            False,
            True,
            "crosses ucx_rdma before the first token",
            id="one-host-rdma",
        ),
        pytest.param(
            ENV | {"NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp"},
            False,
            True,
            "crosses ucx_tcp before the first token",
            id="network",
        ),
    ],
)
def test_unmet_deadline_names_kv_path(env, measured, nvlink, path):
    shape = ModelShape.of(CONFIG)
    found = settings(env | {"NARWHAL_TENSOR_PARALLEL_SIZE": "8", "NARWHAL_TTFT_S": "0.4"})
    found = replace(found, nvlink=nvlink)
    if measured:
        document = calibration((256, 256, 0.9), (2048, 2048, 1.2))
        found = replace(found, measured=calibrated(shape, document, found.lengths))

    message = estimate(shape, found).message

    assert f"the KV of 2048 tokens {path}" in message


def test_estimate_without_a_target_derives_it_with_the_headroom():
    env = {key: value for key, value in ENV.items() if key != "NARWHAL_TTFT_S"}

    found = estimate(ModelShape.of(CONFIG), settings(env), lambda name: f"<{name}>")

    assert found.verdict == "derived"
    assert "<NARWHAL_TTFT_S> is not set" in found.message


# The layout of Qwen3.5-27B: three linear-attention layers to each full-attention layer.
HYBRID_27B = {
    "hidden_size": 5120,
    "intermediate_size": 17408,
    "num_hidden_layers": 64,
    "num_attention_heads": 24,
    "num_key_value_heads": 4,
    "head_dim": 256,
    "layer_types": ["linear_attention"] * 3 + ["full_attention"],
    "linear_num_key_heads": 16,
    "linear_num_value_heads": 48,
    "linear_key_head_dim": 128,
    "linear_value_head_dim": 128,
    "linear_conv_kernel_dim": 4,
    "max_position_embeddings": 262144,
    "dtype": "bfloat16",
}
HYBRID_27B["layer_types"] = HYBRID_27B["layer_types"] * 16
# One SSH host of TP1 engines with a 2.1 s TTFT target, whose margin and router overhead sum
# to 0.15 s.
B200_FLEET = ONE_HOST_ENV | {
    "NARWHAL_TTFT_S": "2.1",
    "NARWHAL_FIRST_TOKEN_MARGIN_S": "0.15",
    "NARWHAL_CALIBRATION_INPUT_TOKENS": "1024,16382,30720",
}


@pytest.mark.parametrize("gpu", ["NVIDIA B200", "NVIDIA GB200"])
def test_a_b200_prices_prefill_near_the_time_its_engines_serve(gpu):
    found = estimate(ModelShape.of(HYBRID_27B), replace(settings(B200_FLEET), gpu=gpu))
    prefill = terms(ModelShape.of(HYBRID_27B), found.settings, 16382).prefill_s

    # Engines served a 16,382-token prompt of this model in 0.77 to 0.90 s.
    assert prefill == pytest.approx(0.8, rel=0.3)
    assert found.data()["prefill_source"] == "gpu_model"
    assert f"at 900 TFLOPS for each {gpu}" in found.message


@pytest.mark.parametrize(
    ("gpu", "rate"),
    [
        ("NVIDIA H100 80GB HBM3", 302.4e12),
        ("NVIDIA H200", 302.4e12),
        ("NVIDIA GH200 480GB", 302.4e12),
        ("NVIDIA A100-SXM4-80GB", 124.8e12),
        ("NVIDIA L40S", None),
        ("NVIDIA RTX A1000", None),
        ("", None),
    ],
)
def test_the_prefill_rate_is_a_share_of_the_peak_of_the_gpu_model(gpu, rate):
    assert replace(settings(ENV), gpu=gpu).prefill_rate() == (
        None if rate is None else pytest.approx(rate)
    )


@pytest.mark.parametrize("gpu", ["", "NVIDIA L40S"])
def test_an_unknown_gpu_keeps_the_default_prefill_rate(gpu):
    shape = ModelShape.of(HYBRID_27B)

    found = estimate(shape, replace(settings(B200_FLEET), gpu=gpu))

    assert found.data()["prefill_s"] == pytest.approx(15.256, abs=1e-3)
    assert terms(shape, found.settings, 16382).prefill_s == pytest.approx(7.674, abs=1e-3)
    assert found.data()["prefill_source"] == "default"
    assert "at the default 100 TFLOPS for each GPU" in found.message
    assert found.longest_fit == 2838


def test_a_b200_fleet_fits_longer_calibration_lengths_than_the_default_rate():
    shape = ModelShape.of(HYBRID_27B)
    found = replace(settings(B200_FLEET), gpu="NVIDIA B200")

    assert estimate(shape, settings(B200_FLEET)).longest_fit == 2838
    assert longest_fit(shape, found) == MAX_DISCOVERED_CONTEXT - MIN_OUTPUT_TOKENS == 16382


@pytest.mark.parametrize(
    ("measured", "transfer"),
    [
        pytest.param(None, ONE_HOST_NVLINK, id="default"),
        pytest.param(Measured(0.01, 500e9, 4096), (0.01, 500e9), id="calibrated"),
    ],
)
def test_one_host_with_nvlink_prices_the_kv_transfer_from_the_nvlink_fits(measured, transfer):
    found = replace(settings(ONE_HOST_ENV), measured=measured)

    assert found.transfer() == (ONE_HOST_TCP if measured is None else transfer)
    assert replace(found, nvlink=True).transfer() == transfer
    for env in (ENV, ONE_HOST_ENV | {"NARWHAL_TRANSFER_TRANSPORT": "ucx_rdma"}):
        priced = settings(env)
        assert replace(priced, nvlink=True).transfer() == TRANSFER[priced.transport]


def test_a_b200_fleet_on_one_nvlink_host_no_longer_exceeds_at_30720_tokens_on_a_first_plan():
    shape = ModelShape.of(HYBRID_27B)
    found = replace(settings(B200_FLEET), gpu="NVIDIA B200")

    without, linked = estimate(shape, found), estimate(shape, replace(found, nvlink=True))

    assert without.verdict == "exceeds"
    # Today's 3 GB/s transfer: 1.2 * (0.05 + 2.167 GB / 3 GB/s) + 0.5 + 0.15.
    assert without.data()["deadline_s"] == pytest.approx(1.577, abs=1e-3)
    assert (without.data()["nvlink"], linked.data()["nvlink"]) == (False, True)
    assert linked.verdict in ("fits", "close")


@pytest.mark.parametrize(
    ("context", "fit"),
    [
        pytest.param({}, MAX_DISCOVERED_CONTEXT - MIN_OUTPUT_TOKENS, id="launch-default"),
        pytest.param({"NARWHAL_CONTEXT_LENGTH": "8192"}, 8192 - MIN_OUTPUT_TOKENS, id="shorter"),
        pytest.param({"NARWHAL_CONTEXT_LENGTH": "32768"}, None, id="longer"),
    ],
)
def test_the_fleet_context_length_bounds_the_longest_fit(context, fit):
    shape = ModelShape.of(HYBRID_27B)
    found = replace(settings(B200_FLEET | context), gpu="NVIDIA B200", nvlink=True)

    longest = longest_fit(shape, found)

    if fit is None:
        assert MAX_DISCOVERED_CONTEXT < longest < max(found.lengths)
        assert terms(shape, found, longest).total_s <= found.ttft_s
    else:
        assert longest == fit


def test_a_b200_fleet_with_a_calibrated_transfer_no_longer_exceeds_at_30720_tokens():
    shape = ModelShape.of(HYBRID_27B)
    # A transfer between the GPUs of one host, measured up to 30,720 tokens.
    measured = replace(settings(B200_FLEET), measured=Measured(0.05, 50e9, 30720))

    assert estimate(shape, measured).verdict == "exceeds"
    assert estimate(shape, replace(measured, gpu="NVIDIA B200")).verdict in ("fits", "close")


def test_engine_profiles_price_prefill_with_the_slowest_engines_curve():
    shape = ModelShape.of(HYBRID_27B)
    fast, slow = (
        replace(
            nominal_profile(
                iid,
                prefill_token_s=token_s,
                token_interval_s=0.02,
                kv_capacity_tokens=100000,
                max_requests=8,
            ),
            ttft_a=2e-10,
            ttft_c=0.03,
        )
        for iid, token_s in (("n1", 4.0e-5), ("n2", 4.4e-5))
    )
    found = replace(settings(B200_FLEET), gpu="NVIDIA B200", profiles=(fast, slow))

    estimated = estimate(shape, found)

    assert estimated.data()["prefill_s"] == pytest.approx(slow.prefill_time(30720))
    assert terms(shape, found, 16382).prefill_s == pytest.approx(0.8, rel=0.3)
    assert estimated.data()["prefill_source"] == "profile"
    assert "from the profile of the slowest engine" in estimated.message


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
    """Path of a profile store with two engines of different prefill and token interval times."""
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
