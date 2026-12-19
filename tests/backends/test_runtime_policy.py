"""Tests for the runtime validation of each launcher."""

from __future__ import annotations

import pytest

from narwhal.backends import load

PIN = "ab" * 32
FULL = {
    "vllm": {
        "expected_packages": {"vllm": "0.30.0", "nixl-rocm": "0.7.0", "vllm-gguf-plugin": "1"},
        "kv_lease_s": 6,
        "gguf_plugin_python_sha256": PIN,
        "gguf_plugin_extension_sha256": PIN,
        "context_length": 8192,
        "max_sequences": 8,
        "tokenizer": "/model",
        "prefix_caching": True,
        "kv_events": True,
        "extra_args": [
            "--gpu-memory-utilization",
            "0.5",
            "--enforce-eager",
            "--load-format",
            "gguf",
        ],
        "environment": {"VLLM_LOGGING_LEVEL": "INFO", "LD_LIBRARY_PATH": "/opt/lib"},
    },
    "sglang": {
        "expected_packages": {"sglang": "0.5.23", "mooncake-transfer-engine-cuda13": "0.3.6"},
        "block_size": 1,
        "max_sequences": 256,
        "extra_args": ["--mem-fraction-static", "0.4", "--disable-overlap-schedule"],
        "environment": {"MC_INTRANODE_NVLINK": "1"},
    },
    "trtllm": {
        "connector": "nixl",
        "block_size": 32,
        "kv_lease_s": 6,
        "memory_reserve_mib": 1024,
        "bound_kv_cache": True,
        "guided_decoding": False,
        "kv_events": False,
        "extra_args": ["--free_gpu_memory_fraction", "1", "--trust_remote_code"],
        "environment": {"TLLM_LOG_LEVEL": "INFO"},
    },
}


def validate(name, record):
    """Validate a runtime record with the launcher of a backend."""
    load(name).engine_launcher().validate_runtime(record)


@pytest.mark.parametrize("name", ["vllm", "sglang", "trtllm"])
def test_validate_runtime_accepts_every_documented_field(runtime, name):
    validate(name, runtime(name, **FULL[name]))


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        pytest.param({"model_dtype": "float32"}, "runtime.model_dtype", id="model-dtype"),
        pytest.param({"kv_cache_dtype": "fp8_e5m2"}, "runtime.kv_cache_dtype", id="e5m2-cache"),
        pytest.param({"kv_cache_dtype": "nvfp4"}, "runtime.kv_cache_dtype", id="nvfp4-cache"),
        pytest.param({"max_sequences": 0}, "runtime.max_sequences", id="max-sequences"),
        pytest.param({"tokenizer": "--x"}, "runtime.tokenizer", id="tokenizer"),
        pytest.param({"prefix_caching": "yes"}, "runtime.prefix_caching", id="prefix-caching"),
        pytest.param(
            {"kv_events": True, "prefix_caching": False}, "runtime.kv_events", id="events"
        ),
        pytest.param({"extra_args": ["--unknown"]}, "--unknown", id="unknown-option"),
        pytest.param({"extra_args": "--x"}, "extra_args", id="args-not-list"),
        pytest.param({"environment": {"OTHER_VAR": "1"}}, "OTHER_VAR", id="foreign-variable"),
        pytest.param({"environment": {"UCX_TLS": "rc"}}, "UCX_TLS", id="managed-variable"),
        pytest.param({"environment": {"UCX_X": "a\nb"}}, "UCX_X", id="multiline-value"),
    ],
)
@pytest.mark.parametrize("name", ["vllm", "sglang", "trtllm"])
def test_validate_runtime_rejects_what_no_backend_accepts(runtime, name, fields, problem):
    with pytest.raises(ValueError, match=problem):
        validate(name, runtime(name, **fields))


KV_CACHE_DTYPES = {
    "vllm": ("auto", "fp8", "fp8_e4m3"),
    "sglang": ("auto", "fp8_e4m3"),
    "trtllm": ("auto", "fp8"),
}


@pytest.mark.parametrize(
    ("name", "dtype"),
    [(name, dtype) for name, dtypes in KV_CACHE_DTYPES.items() for dtype in dtypes],
)
def test_validate_runtime_accepts_backend_kv_cache_dtypes(runtime, name, dtype):
    validate(name, runtime(name, kv_cache_dtype=dtype))


@pytest.mark.parametrize("name", KV_CACHE_DTYPES)
def test_launcher_lists_backend_kv_cache_dtypes(name):
    assert load(name).engine_launcher().kv_cache_dtypes == KV_CACHE_DTYPES[name]


@pytest.mark.parametrize(
    ("name", "dtype"), [("vllm", "fp8_e5m2"), ("sglang", "fp8"), ("trtllm", "fp8_e4m3")]
)
def test_validate_runtime_names_backend_kv_cache_dtypes(runtime, name, dtype):
    allowed = ", ".join(KV_CACHE_DTYPES[name])

    with pytest.raises(ValueError, match=rf"runtime\.kv_cache_dtype must be one of {allowed}\."):
        validate(name, runtime(name, kv_cache_dtype=dtype))


@pytest.mark.parametrize(
    ("name", "flag", "field"),
    [
        ("vllm", "--max-model-len", "context_length"),
        ("vllm", "--kv-events-config", "kv_events"),
        ("sglang", "--page-size", "block_size"),
        ("sglang", "--disable-radix-cache", "prefix_caching"),
        ("trtllm", "--max_batch_size", "max_sequences"),
    ],
)
def test_validate_runtime_rejects_an_extra_argument_a_runtime_field_sets(
    runtime, name, flag, field
):
    with pytest.raises(ValueError, match=f"sets {flag}, which runtime.{field} sets"):
        validate(name, runtime(name, extra_args=[flag, "1"]))


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("vllm", ["--tool-call-parser", "hermes", "--enable-auto-tool-choice"]),
        ("sglang", ["--tool-call-parser", "qwen"]),
        ("trtllm", ["--tool_parser", "qwen3"]),
    ],
)
def test_launcher_accepts_tool_call_options(runtime, name, args):
    validate(name, runtime(name, extra_args=args))


def test_vllm_auto_tool_choice_requires_parser(runtime):
    with pytest.raises(ValueError, match="requires --tool-call-parser"):
        validate("vllm", runtime("vllm", extra_args=["--enable-auto-tool-choice"]))


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        pytest.param({"expected_packages": {"vllm": "0.30.0"}}, "NIXL", id="no-nixl"),
        pytest.param({"expected_packages": {"vllm": "<1", "nixl": "1"}}, "resolved", id="range"),
        pytest.param({"block_size": 0}, "runtime.block_size", id="block-size"),
        pytest.param({"block_size": None}, "runtime.block_size", id="no-block-size"),
        pytest.param({"kv_lease_s": 5}, "runtime.kv_lease_s", id="short-lease"),
        pytest.param({"kv_lease_s": 6.0}, "runtime.kv_lease_s", id="float-lease"),
        pytest.param({"gguf_plugin_python_sha256": PIN}, "gguf_plugin", id="one-pin"),
        pytest.param({"gguf_plugin_python_sha256": "x", "gguf_plugin_extension_sha256": PIN},
                     "gguf_plugin", id="bad-pin"),
        pytest.param({"extra_args": ["--gpu-memory-utilization"]}, "--gpu-memory", id="no-value"),
        pytest.param({"environment": {"VLLM_API_KEY": "k"}}, "VLLM_API_KEY", id="managed-key"),
        pytest.param({"environment": {"VLLM_SKIP_COMPAT": "1"}}, "SKIP_COMPAT", id="skip-compat"),
        pytest.param({"environment": {"VLLM_TOKEN": "t"}}, "VLLM_TOKEN", id="secret-name"),
    ],
)  # fmt: skip
def test_vllm_validate_runtime_rejects_a_record_vllm_cannot_launch(runtime, fields, problem):
    with pytest.raises(ValueError, match=problem):
        validate("vllm", runtime("vllm", **fields))


MOONCAKE = "mooncake-transfer-engine"
PREFILL = "--prefill-attention-backend"
DECODE = "--decode-attention-backend"
CHUNK = "--chunked-prefill-size"
MAMBA = "--mamba-radix-cache-strategy"


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        pytest.param({"connector": "nixl"}, "runtime.connector", id="connector"),
        pytest.param({"expected_packages": {"sglang": "0.5.23"}}, MOONCAKE, id="no-mooncake"),
        pytest.param({"expected_packages": {"sglang": "1", MOONCAKE: "1", f"{MOONCAKE}-cu12": "1"}},
                     MOONCAKE, id="two-builds"),
        pytest.param({"role": "decode"}, "runtime.role", id="role"),
        pytest.param({"decode_cuda_graph_memory_gb": 0}, "graph_memory", id="zero-graphs"),
        pytest.param({"decode_cuda_graph_memory_gb": True}, "graph_memory", id="bool-graphs"),
        pytest.param({"decode_cuda_graph_memory_gb": float("nan")}, "graph_memory", id="nan"),
        pytest.param({"block_size": 24}, "block_size must be 1, 16, 32, 64 or 128", id="page-size"),
        pytest.param({"extra_args": [PREFILL, "trtllm_mha"]}, "page size 64 instead of 1",
                     id="backend-page"),
        pytest.param({"block_size": 32, "extra_args": [DECODE, "hpc_ops"]},
                     r"needs runtime\.block_size 64\.", id="decode-backend-page"),
        pytest.param({"block_size": 64, "extra_args": [CHUNK, "1000"]}, "multiple of runtime",
                     id="chunk-page"),
        pytest.param({"extra_args": [CHUNK, "8k"]}, "must be an integer", id="chunk-text"),
        pytest.param({"block_size": 64, "extra_args": [MAMBA, "no_buffer"]},
                     "no_buffer needs runtime.block_size 1", id="no-buffer-page"),
        pytest.param({"max_sequences": 257}, "from 1 to 256", id="max-requests"),
        pytest.param({"extra_args": ["--enable-mixed-chunk"] * 2}, "repeats", id="repeated-flag"),
        pytest.param({"environment": {"SGLANG_HOST_IP": "h"}}, "SGLANG_HOST_IP", id="managed"),
    ],
)  # fmt: skip
def test_sglang_validate_runtime_rejects_a_record_sglang_cannot_launch(runtime, fields, problem):
    with pytest.raises(ValueError, match=problem):
        validate("sglang", runtime("sglang", **fields))


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"block_size": 64, "extra_args": [PREFILL, "trtllm_mha", CHUNK, "16384"]},
                     id="release"),
        pytest.param({"block_size": 128, "extra_args": [DECODE, "trtllm_mha"]},
                     id="decode-backend"),
        pytest.param({"extra_args": [PREFILL, "flashinfer", CHUNK, "-1"]}, id="page-1"),
    ],
)  # fmt: skip
def test_sglang_validate_runtime_accepts_a_page_size_its_backends_support(runtime, fields):
    validate("sglang", runtime("sglang", **fields))


SHARE = "--free_gpu_memory_fraction"


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        pytest.param({"connector": "mooncake"}, "runtime.connector", id="connector"),
        pytest.param({"expected_packages": {"torch": "2"}}, "tensorrt_llm", id="no-tensorrt-llm"),
        pytest.param({"block_size": 24}, "runtime.block_size", id="block-size"),
        pytest.param({"kv_lease_s": 5}, "runtime.kv_lease_s", id="short-lease"),
        pytest.param({"memory_reserve_mib": 0}, "runtime.memory_reserve_mib", id="reserve"),
        pytest.param({"bound_kv_cache": "yes"}, "runtime.bound_kv_cache", id="bound-not-bool"),
        pytest.param({"guided_decoding": "no"}, "runtime.guided_decoding", id="guided-not-bool"),
        pytest.param({"bound_kv_cache": True}, SHARE, id="bound-no-share"),
        pytest.param({"bound_kv_cache": True, "extra_args": [SHARE, "1.5"]}, SHARE, id="high"),
        pytest.param({"bound_kv_cache": True, "extra_args": [SHARE, "half"]}, SHARE, id="text"),
        pytest.param({"environment": {"TRTLLM_UCX_INTERFACE": "e"}}, "TRTLLM_UCX", id="managed"),
    ],
)  # fmt: skip
def test_trtllm_validate_runtime_rejects_a_record_trtllm_cannot_launch(runtime, fields, problem):
    with pytest.raises(ValueError, match=problem):
        validate("trtllm", runtime("trtllm", **fields))


def test_trtllm_validate_runtime_requires_the_context_length(runtime):
    record = runtime("trtllm")
    del record["context_length"]

    with pytest.raises(ValueError, match=r"runtime\.context_length is required"):
        validate("trtllm", record)
