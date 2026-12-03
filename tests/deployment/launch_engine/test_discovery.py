"""Test the launch plan helpers that discovery runs."""

from __future__ import annotations

import hashlib
import json

import pytest

from narwhal.deployment.launch_engine.plan import (
    discovered_launch_settings,
    discovered_record,
    discovered_settings,
    gpu_transport,
    image_environment,
    launch_dtype,
    model_facts,
    requires_remote_code,
    unloadable_dtype,
)


def policy(**entries: str):
    """Read launch policy entries, with a default for each unset one."""
    return lambda name, default: entries.get(name, default)


@pytest.mark.parametrize(
    ("found", "entries", "expected"),
    [
        ("float16", {}, "float16"),
        (None, {}, "bfloat16"),
        ("float32", {"MODEL_DTYPE": "float16"}, "float16"),
    ],
    ids=["checkpoint", "default", "policy"],
)
def test_launch_dtype_takes_the_policy_then_the_checkpoint_dtype(found, entries, expected):
    assert launch_dtype(found, policy(**entries)) == expected


def test_launch_dtype_refuses_a_dtype_no_engine_loads():
    with pytest.raises(ValueError, match="NARWHAL_MODEL_DTYPE"):
        launch_dtype("float32", policy())


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ({"torch_dtype": "float32"}, "float32"),
        ({"text_config": {"dtype": "bfloat16"}, "torch_dtype": "float32"}, None),
        ({}, None),
    ],
    ids=["unloadable", "text-config", "unset"],
)
def test_unloadable_dtype_names_a_checkpoint_dtype_no_engine_loads(model, expected):
    assert unloadable_dtype(model) == expected


OBSERVED = {
    "model_dtype": "bfloat16",
    "max_model_len": 131072,
    "image_environment": {"VLLM_USE_V1": "1"},
    "packages": {"vllm": "0.11.0"},
}


def test_discovered_settings_cap_the_context_and_merge_the_policy_environment():
    dtype, context, args, environment, overrides = discovered_settings(
        OBSERVED, policy(ENGINE_ENV='{"UCX_LOG_LEVEL": "warn"}'), ["--enforce-eager"]
    )

    assert (dtype, context, args) == ("bfloat16", 16384, ["--enforce-eager"])
    assert environment == {"VLLM_USE_V1": "1", "UCX_LOG_LEVEL": "warn"}
    assert overrides == {"UCX_LOG_LEVEL": "warn"}


@pytest.mark.parametrize(
    ("entries", "cause"),
    [({"ENGINE_ARGS": "{}"}, "ENGINE_ARGS"), ({"ENGINE_ENV": "[]"}, "ENGINE_ENV")],
)
def test_discovered_settings_refuse_policy_entries_of_the_wrong_json_type(entries, cause):
    with pytest.raises(ValueError, match=cause):
        discovered_settings(OBSERVED, policy(**entries), [])


def test_discovered_launch_settings_read_switches_and_the_tokenizer():
    fields = discovered_launch_settings(
        policy(PREFIX_CACHING="false", KV_EVENTS="true", TOKENIZER="/tok")
    )

    assert fields == {"prefix_caching": False, "kv_events": True, "tokenizer": "/tok"}
    assert discovered_launch_settings(policy()) == {}


def test_discovered_launch_settings_refuse_a_switch_that_is_no_boolean():
    with pytest.raises(ValueError, match="NARWHAL_KV_EVENTS"):
        discovered_launch_settings(policy(KV_EVENTS="yes"))


def test_discovered_record_holds_the_runtime_and_the_sequence_limit():
    record = discovered_record(
        "vllm", "nixl", OBSERVED, "bfloat16", 4096, {"tokenizer": "/t"}, policy(MAX_SEQUENCES="8")
    )

    assert record == {
        "backend": "vllm",
        "connector": "nixl",
        "expected_packages": {"vllm": "0.11.0"},
        "model_dtype": "bfloat16",
        "kv_cache_dtype": "auto",
        "context_length": 4096,
        "tokenizer": "/t",
        "max_sequences": 8,
    }


def test_image_environment_keeps_prefixed_and_library_path_variables():
    variables = [
        ("VLLM_USE_V1", "1"),
        ("VLLM_API_KEY", "key"),
        ("VLLM_SKIP_COMPAT_CHECK", "1"),
        ("UCX_TLS", "all"),
        ("LD_LIBRARY_PATH", "/lib"),
        ("HOME", "/root"),
    ]

    assert image_environment(variables, ("VLLM_", "UCX_"), {"UCX_TLS"}) == {
        "VLLM_USE_V1": "1",
        "LD_LIBRARY_PATH": "/lib",
    }


def test_model_facts_describe_the_checkpoint_configuration(model_dir):
    config = {
        "text_config": {"torch_dtype": "float16", "layer_types": ["mamba", "attention"]},
        "vision_config": {},
        "auto_map": {"AutoModel": "m.Model"},
    }
    (model_dir / "config.json").write_text(json.dumps(config))

    facts = model_facts(str(model_dir))

    assert facts == {
        "model_sha256": hashlib.sha256((model_dir / "config.json").read_bytes()).hexdigest(),
        "requires_trust_remote_code": True,
        "conv_state_layers": True,
        "multimodal": True,
        "model_dtype": "float16",
        "max_model_len": 16384,
    }


@pytest.mark.parametrize(
    "config",
    [
        {"linear_attn_config": {"kda_layers": [1], "short_conv_kernel_size": 4}},
        {"mamba_d_conv": 4},
        {"linear_conv_kernel_dim": 4, "layer_types": ["linear_attention"]},
    ],
    ids=["kda", "mamba", "linear-attention"],
)
def test_model_facts_detect_convolutional_state_layers(model_dir, config):
    (model_dir / "config.json").write_text(json.dumps(config))

    assert model_facts(str(model_dir))["conv_state_layers"] is True


def test_requires_remote_code_reads_the_tokenizer_on_request(model_dir):
    (model_dir / "tokenizer_config.json").write_text(json.dumps([{"auto_map": {"A": "b"}}]))

    assert requires_remote_code(model_dir) is True
    assert requires_remote_code(model_dir, include_tokenizer=False) is False


@pytest.mark.parametrize(
    ("transfer", "visibility", "pod", "expected"),
    [
        ({"transport": "ucx_tcp"}, "CUDA_VISIBLE_DEVICES", False, "cuda"),
        ({"transport": "ucx_tcp"}, "CUDA_VISIBLE_DEVICES", True, "cuda_copy"),
        ({"transport": "ucx_rdma"}, "ROCR_VISIBLE_DEVICES", False, "rocm_copy"),
        ({"transport": "ucx_tcp"}, "ROCR_VISIBLE_DEVICES", False, "rocm"),
    ],
    ids=["tcp-cuda", "pod", "rdma-rocm", "tcp-rocm"],
)
def test_gpu_transport_defaults_by_runtime_and_transport(transfer, visibility, pod, expected):
    assert gpu_transport("engine-1", transfer, visibility, pod=pod) == expected


def test_gpu_transport_refuses_cuda_ipc_for_a_pod():
    with pytest.raises(ValueError, match=r"engine-1: transfer\.gpu_tls"):
        gpu_transport("engine-1", {"gpu_tls": "cuda"}, "CUDA_VISIBLE_DEVICES", pod=True)
