"""Tests for the runtime settings that each launcher derives from a discovered image."""

from __future__ import annotations

import pytest

from narwhal.backends import load
from narwhal.backends.sglang.discovery import at_least
from narwhal.deployment.launch_engine.plan import option

PIN = "cd" * 32
PACKAGES = {
    "vllm": {"vllm": "0.30.0", "nixl": "0.7.0", "vllm-gguf-plugin": "1.0"},
    "sglang": {"sglang": "0.5.23", "mooncake-transfer-engine": "0.3.6"},
    "trtllm": {"tensorrt_llm": "1.4.0"},
}
CONNECTORS = {"vllm": "nixl", "sglang": "mooncake", "trtllm": "ucx"}
POLICY = {"DECODE_CUDA_GRAPH_MEMORY_GB": "2"}
DECODE = ["--decode-attention-backend", "flashinfer"]
PREFILL = "--prefill-attention-backend"
B200 = "NVIDIA B200"


def discover(name, setting, values=POLICY, **observed):
    """Runtime settings that a launcher derives from observed facts."""
    facts = {"packages": PACKAGES[name], "image_environment": {}, "max_model_len": 32768}
    facts.update(observed)
    return load(name).engine_launcher().discovered_runtime(facts, setting(values), CONNECTORS[name])


@pytest.mark.parametrize("name", ["vllm", "sglang", "trtllm"])
def test_discovered_runtime_passes_the_launchers_own_validation(setting, name):
    record = discover(name, setting, {**POLICY, "MAX_SEQUENCES": "16", "TOKENIZER": "/tok"})

    load(name).engine_launcher().validate_runtime(record)
    assert (record["context_length"], record["max_sequences"]) == (16384, 16)
    assert record["tokenizer"] == "/tok"


@pytest.mark.parametrize(
    ("name", "flag"),
    [("vllm", "--trust-remote-code"), ("sglang", "--trust-remote-code"),
     ("trtllm", "--trust_remote_code")],
)  # fmt: skip
def test_discovery_trusts_remote_code_that_the_checkpoint_ships(setting, name, flag):
    record = discover(name, setting, requires_trust_remote_code=True)

    assert record["extra_args"].count(flag) == 1


@pytest.mark.parametrize(
    ("name", "dtype"), [("vllm", "fp8"), ("sglang", "fp8_e4m3"), ("trtllm", "fp8")]
)
def test_discovery_reads_kv_cache_dtype(setting, name, dtype):
    record = discover(name, setting, {**POLICY, "KV_CACHE_DTYPE": dtype})

    load(name).engine_launcher().validate_runtime(record)
    assert record["kv_cache_dtype"] == dtype
    assert discover(name, setting)["kv_cache_dtype"] == "auto"


def test_vllm_discovery_starts_from_the_documented_defaults(setting):
    record = discover("vllm", setting, model_dtype="float16", image_environment={"VLLM_A": "1"})

    assert record["extra_args"] == ["--gpu-memory-utilization", "0.9"]
    assert (record["block_size"], record["max_sequences"]) == (128, 64)
    assert record["model_dtype"] == "float16"
    assert record["environment"] == {"VLLM_A": "1"}


def test_vllm_discovery_sets_the_ds_layout_for_convolutional_ssm_state(setting):
    record = discover("vllm", setting, conv_state_layers=True)

    assert record["environment"]["VLLM_SSM_CONV_STATE_LAYOUT"] == "DS"


def test_vllm_discovery_rejects_another_convolutional_state_layout(setting):
    values = {"ENGINE_ENV": '{"VLLM_SSM_CONV_STATE_LAYOUT": "SD"}'}

    with pytest.raises(ValueError, match="VLLM_SSM_CONV_STATE_LAYOUT=DS"):
        discover("vllm", setting, values, conv_state_layers=True)


def test_vllm_discovery_rejects_an_unreadable_language_model_only_setting(setting):
    with pytest.raises(ValueError, match="NARWHAL_LANGUAGE_MODEL_ONLY"):
        discover("vllm", setting, {"LANGUAGE_MODEL_ONLY": "yes"})


GGUF_PINS = {"GGUF_PLUGIN_PYTHON_SHA256": PIN, "GGUF_PLUGIN_EXTENSION_SHA256": PIN}


@pytest.mark.parametrize(
    ("values", "multimodal", "text_only"),
    [
        pytest.param(GGUF_PINS, True, True, id="multimodal"),
        pytest.param({**GGUF_PINS, "LANGUAGE_MODEL_ONLY": "false"}, True, False, id="encoders"),
        pytest.param(GGUF_PINS, False, False, id="text-model"),
    ],
)  # fmt: skip
def test_vllm_discovery_launches_a_gguf_file_with_its_configuration_and_pins(
    setting, values, multimodal, text_only
):
    record = discover("vllm", setting, values, model_file="/m/q4.gguf", multimodal=multimodal)

    args = record["extra_args"]
    assert args[args.index("--load-format") + 1] == "gguf"
    assert args[args.index("--hf-config-path") + 1] == "/model"
    assert ("--language-model-only" in args) is text_only
    assert record["tokenizer"] == "/model"
    assert record["gguf_plugin_python_sha256"] == record["gguf_plugin_extension_sha256"] == PIN


@pytest.mark.parametrize(
    ("values", "eager"),
    [(GGUF_PINS, True), ({**GGUF_PINS, "ENGINE_ARGS": "[]"}, False)],
    ids=["default", "engine-args"],
)
def test_vllm_discovery_starts_a_gguf_model_eager_by_default(setting, values, eager):
    record = discover("vllm", setting, values, model_file="/m/q4.gguf")

    assert ("--enforce-eager" in record["extra_args"]) is eager


@pytest.mark.parametrize(
    ("values", "observed", "problem"),
    [
        pytest.param(GGUF_PINS, {"model_file": "/m/model.bin"}, "NARWHAL_MODEL_PATH", id="bin"),
        pytest.param({}, {"model_file": "/m/q4.gguf"}, "GGUF_PLUGIN", id="no-pins"),
        pytest.param(GGUF_PINS, {"model_file": "/m/q4.gguf", "packages": {"vllm": "1"}},
                     "vllm-gguf-plugin", id="no-plugin"),
    ],
)  # fmt: skip
def test_vllm_discovery_rejects_an_unlaunchable_gguf_model(setting, values, observed, problem):
    with pytest.raises(ValueError, match=problem):
        discover("vllm", setting, values, **observed)


def test_sglang_discovery_requires_the_decode_cuda_graph_budget(setting):
    with pytest.raises(ValueError, match="NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB"):
        discover("sglang", setting, {})


@pytest.mark.parametrize(
    ("version", "values", "conv", "added"),
    [
        pytest.param("0.5.23", POLICY, True, DECODE, id="current"),
        pytest.param("0.5.23", {**POLICY, "ENGINE_ARGS": '["--decode-attention-backend", "x"]'},
                     False, ["--decode-attention-backend", "x"], id="current-chosen-backend"),
        pytest.param("1.0.0", POLICY, True, [*DECODE, "--prefill-attention-backend", "flashinfer"],
                     id="prefill-release"),
        pytest.param("1.0.0", {**POLICY, "ENGINE_ARGS": '["--prefill-attention-backend", "x"]'},
                     False, ["--prefill-attention-backend", "x", *DECODE],
                     id="prefill-chosen-backend"),
        pytest.param("1.0.0rc1", POLICY, False, DECODE, id="prefill-pre-release"),
        pytest.param("0.5.22", POLICY, True,
                     ["--mamba-radix-cache-strategy", "no_buffer", "--disable-overlap-schedule"],
                     id="earlier-ssm"),
        pytest.param("0.5.22", POLICY, False, [], id="earlier-attention"),
        pytest.param("0.5.22", {**POLICY, "PREFIX_CACHING": "false"}, True, [], id="no-cache"),
    ],
)  # fmt: skip
def test_sglang_discovery_adds_the_scheduler_settings_of_its_release(
    setting, version, values, conv, added
):
    packages = {**PACKAGES["sglang"], "sglang": version}

    record = discover("sglang", setting, values, packages=packages, conv_state_layers=conv)

    load("sglang").engine_launcher().validate_runtime(record)
    assert record["extra_args"] == added


@pytest.mark.parametrize(
    ("version", "gpu", "values", "page", "prefill"),
    [
        pytest.param("1.0.0", B200, POLICY, 64, "trtllm_mha", id="b200"),
        pytest.param("1.0.0", "NVIDIA GB200", POLICY, 64, "trtllm_mha", id="gb200"),
        pytest.param("1.0.0", "NVIDIA B300 SXM6 AC", POLICY, 64, "trtllm_mha", id="b300"),
        pytest.param("1.0.0", "NVIDIA H100 80GB HBM3", POLICY, None, "flashinfer", id="h100"),
        pytest.param("1.0.0", "NVIDIA A100-SXM4-80GB", POLICY, None, "flashinfer", id="a100"),
        pytest.param("1.0.0", "NVIDIA RTX PRO 6000 Blackwell Server Edition", POLICY, None,
                     "flashinfer", id="sm120-blackwell"),
        pytest.param("1.0.0", B200, {**POLICY, "BLOCK_SIZE": "128"}, 128, "trtllm_mha",
                     id="b200-page-128"),
        pytest.param("1.0.0", B200, {**POLICY, "BLOCK_SIZE": "1"}, 1, "flashinfer",
                     id="b200-page-1"),
        pytest.param("1.0.0", "NVIDIA H100 80GB HBM3", {**POLICY, "BLOCK_SIZE": "64"}, 64,
                     "flashinfer", id="h100-page-64"),
        pytest.param("1.0.0", B200, {**POLICY, "ENGINE_ARGS": f'["{PREFILL}", "triton"]'}, 64,
                     "triton", id="chosen-backend"),
        pytest.param("1.0.0rc1", B200, POLICY, None, None, id="pre-release"),
        pytest.param("0.5.23", B200, POLICY, None, None, id="earlier"),
    ],
)  # fmt: skip
def test_sglang_discovery_sets_the_page_size_of_its_release_and_gpu(
    setting, version, gpu, values, page, prefill
):
    packages = {**PACKAGES["sglang"], "sglang": version}

    record = discover("sglang", setting, values, packages=packages, gpus=[{"name": gpu}])

    load("sglang").engine_launcher().validate_runtime(record)
    assert record.get("block_size") == page
    assert option(record["extra_args"], PREFILL) == prefill


@pytest.mark.parametrize(
    ("version", "values", "problem"),
    [
        pytest.param("1.0.0", {**POLICY, "BLOCK_SIZE": "1",
                               "ENGINE_ARGS": f'["{PREFILL}", "trtllm_mha"]'},
                     "page size 64 instead of 1", id="chosen-backend"),
        pytest.param("0.5.22", {**POLICY, "BLOCK_SIZE": "64"}, "no_buffer needs", id="no-buffer"),
    ],
)  # fmt: skip
def test_sglang_discovery_record_refuses_a_page_size_sglang_would_change(
    setting, version, values, problem
):
    packages = {**PACKAGES["sglang"], "sglang": version}
    record = discover("sglang", setting, values, packages=packages, conv_state_layers=True)

    with pytest.raises(ValueError, match=problem):
        load("sglang").engine_launcher().validate_runtime(record)


@pytest.mark.parametrize(
    ("version", "current"),
    [("0.5.23", True), ("v0.5.24", True), ("0.6", True), ("0.5.23.post1", True),
     ("0.5.23+cu129", True), ("0.5.23rc1", False), ("0.5.23.dev0", False), ("0.5.22", False),
     ("", False)],
)  # fmt: skip
def test_at_least_orders_releases_and_counts_a_pre_release_as_earlier(version, current):
    assert at_least(version, (0, 5, 23)) is current


def test_trtllm_discovery_refuses_cache_events(setting):
    with pytest.raises(ValueError, match="NARWHAL_KV_EVENTS"):
        discover("trtllm", setting, {"KV_EVENTS": "true"})


def test_trtllm_discovery_records_the_backend_and_connector(setting):
    record = discover("trtllm", setting, {"KV_EVENTS": "false", "PREFIX_CACHING": "false"})

    assert (record["backend"], record["connector"]) == ("trtllm", "ucx")
    assert record["prefix_caching"] is False
    assert "kv_events" not in record


def test_trtllm_discovery_reads_guided_decoding(setting):
    record = discover("trtllm", setting, {"GUIDED_DECODING": "false"})

    assert record["guided_decoding"] is False
    load("trtllm").engine_launcher().validate_runtime(record)
    with pytest.raises(ValueError, match="NARWHAL_GUIDED_DECODING"):
        discover("trtllm", setting, {"GUIDED_DECODING": "no"})
