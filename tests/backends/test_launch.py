"""Tests for the serving arguments, environment and limits of each launcher."""

from __future__ import annotations

import json

import pytest

from narwhal.backends import load
from narwhal.deployment.attestation_contract.document import planned_launch

SERVE = {"model": "/model", "served_name": "m", "host": "0.0.0.0", "port": 8000}
EVENTS = {"endpoint": "ipc:///tmp/events.sock", "replay_endpoint": "ipc:///tmp/replay.sock"}


def launcher(name):
    """Launcher of a backend."""
    return load(name).engine_launcher()


def serve(name, runtime, *, kv_events=None, evict_peers=False, **record):
    """Serving arguments and connector settings of a launcher for a runtime."""
    record = {"runtime": runtime, "tensor_parallel_size": 2, **record}
    return launcher(name).serve(record, **SERVE, kv_events=kv_events, evict_peers=evict_peers)


def value(args, flag):
    """Value that follows a flag in the arguments."""
    return args[args.index(flag) + 1]


def values(args, expected):
    """Value of each expected flag in the arguments."""
    return {flag: value(args, flag) for flag in expected}


@pytest.mark.parametrize("name", ["vllm", "sglang", "trtllm"])
def test_dev_runtime_builds_a_record_the_launcher_accepts(runtime, tmp_path, name):
    extra = {"max_model_len": 4096, "max_num_seqs": 8, "environment": {}, "memory_reserve_mib": 1}
    template = {**runtime(name), **extra, "guided_decoding": False}

    record = launcher(name).dev_runtime(template, tmp_path, 0.4)

    launcher(name).validate_runtime(record)
    assert launcher(name).memory_fraction(record["extra_args"]) == "0.4"
    assert (record["context_length"], record["max_sequences"]) == (4096, 8)
    assert record.get("guided_decoding") is (False if name == "trtllm" else None)


def test_vllm_serve_configures_nixl_with_the_runtime_lease(runtime):
    args, connector = serve("vllm", runtime("vllm", kv_lease_s=40))

    extra = {"backends": ["UCX"], "enforce_handshake_compat": True, "kv_lease_duration": 40}
    assert connector == {
        "kv_connector": "NixlConnector",
        "kv_role": "kv_both",
        "kv_load_failure_policy": "fail",
        "kv_connector_extra_config": extra,
    }
    assert json.loads(value(args, "--kv-transfer-config")) == connector
    assert value(args, "--tensor-parallel-size") == "2"


def test_vllm_serve_sets_a_peer_ttl_when_peers_evict_a_stopped_engine(runtime):
    _, connector = serve("vllm", runtime("vllm"), evict_peers=True)

    assert connector["kv_connector_extra_config"]["engine_ttl"] == 60


def test_vllm_attested_launch_gives_the_router_its_handoff_bound(runtime):
    args, _ = serve("vllm", runtime("vllm"))
    backend = load("vllm")

    lease = backend.identity.kv_lease({"launch": {"args": args}})

    assert lease == 30
    assert backend.connector("nixl").handoff_bound(lease) == 25.0


@pytest.mark.parametrize(
    ("fields", "flags"),
    [
        pytest.param({}, [], id="engine-default"),
        pytest.param({"prefix_caching": True}, ["--enable-prefix-caching"], id="on"),
        pytest.param({"prefix_caching": False}, ["--no-enable-prefix-caching"], id="off"),
    ],
)
def test_vllm_serve_passes_the_prefix_cache_switch_the_runtime_sets(runtime, fields, flags):
    args, _ = serve("vllm", runtime("vllm", **fields))

    assert [arg for arg in args if "prefix-caching" in arg] == flags
    assert "--kv-events-config" not in args


@pytest.mark.parametrize(
    ("fields", "kv_events", "config"),
    [
        pytest.param({}, EVENTS,
                     {"enable_kv_cache_events": True, "buffer_steps": 1000, "publisher": "zmq",
                      **EVENTS},
                     id="published"),
        pytest.param({"kv_events": False}, None, {"enable_kv_cache_events": False}, id="off"),
    ],
)  # fmt: skip
def test_vllm_serve_passes_the_cache_event_configuration(runtime, fields, kv_events, config):
    args, _ = serve("vllm", runtime("vllm", **fields), kv_events=kv_events)

    assert json.loads(value(args, "--kv-events-config")) == config


def test_sglang_serve_passes_the_cache_event_configuration(runtime):
    args, _ = serve("sglang", runtime("sglang"), kv_events=EVENTS)

    assert json.loads(value(args, "--kv-events-config")) == {
        "buffer_steps": 1000,
        "publisher": "zmq",
        **EVENTS,
    }


@pytest.mark.parametrize(
    ("name", "earlier_config"),
    [
        pytest.param("vllm", {"enable_kv_cache_events": True}, id="vllm"),
        pytest.param("sglang", {"publisher": "zmq", **EVENTS}, id="sglang"),
    ],
)
def test_launch_record_leaves_out_the_cache_event_configuration(runtime, name, earlier_config):
    args, _ = serve(name, runtime(name), kv_events=EVENTS)
    index = args.index("--kv-events-config") + 1
    earlier = [*args[:index], json.dumps(earlier_config), *args[index + 1 :]]
    plan = {
        "engine": name,
        "expected_packages": {},
        "model_config_sha256": "",
        "model_tree_sha256": "",
        "launcher_code_sha256": "",
        "cache_capture_code_sha256": "",
    }

    assert planned_launch({**plan, "args": args}, "image") == planned_launch(
        {**plan, "args": earlier}, "image"
    )


def test_vllm_limits_media_hosts(runtime):
    args, _ = serve("vllm", runtime("vllm", media_domains=["a.example", "b.example"]))

    start = args.index("--allowed-media-domains")
    assert args[start + 1 : start + 4] == ["a.example", "b.example", "--kv-transfer-config"]
    env = launcher("vllm").engine_env("10.0.0.7", 5600, "")
    assert env["VLLM_MEDIA_URL_ALLOW_REDIRECTS"] == "0"
    assert env["VLLM_MEDIA_CONNECTOR"] == "http"


@pytest.mark.parametrize(
    "fields",
    [
        {"environment": {"VLLM_MEDIA_URL_ALLOW_REDIRECTS": "1"}},
        {"environment": {"VLLM_MEDIA_CONNECTOR": "other"}},
        {"extra_args": ["--allowed-media-domains", "b.example"]},
        {"media_domains": ["--trust-remote-code"]},
    ],
    ids=["redirects", "connector", "extra-arg", "flag"],
)
def test_vllm_rejects_media_override(runtime, fields):
    with pytest.raises(ValueError, match=r"(?i)media"):
        launcher("vllm").validate_runtime(runtime("vllm", **fields))


@pytest.mark.parametrize("name", ["sglang", "trtllm"])
def test_media_domains_require_vllm(runtime, name):
    with pytest.raises(ValueError, match="Narwhal does not support it for"):
        launcher(name).validate_runtime(runtime(name, media_domains=["a.example"]))


SGLANG_FLAGS = {"--page-size": "1", "--attention-backend": "triton", "--stream-interval": "1",
                "--max-running-requests": "256", "--disaggregation-mode": "prefill",
                "--disaggregation-transfer-backend": "mooncake"}  # fmt: skip


def test_sglang_serve_launches_every_engine_as_a_switchable_prefill_engine(runtime):
    args, transfer = serve("sglang", runtime("sglang", extra_args=["--mem-fraction-static", "0.5"]))

    assert transfer == {
        "transfer_backend": "mooncake",
        "launch_role": "prefill",
        "role_switch": True,
        "decode_cuda_graph_memory_gb": 2.0,
        "max_running_requests_set": False,
    }
    assert values(args, SGLANG_FLAGS) == SGLANG_FLAGS
    assert "--enable-pd-role-switch" in args
    assert "--disaggregation-decode-enable-radix-cache" in args
    assert launcher("sglang").memory_fraction(args) == "0.5"


def test_sglang_serve_launches_the_page_size_of_the_runtime(runtime):
    paged = ["--prefill-attention-backend", "trtllm_mha"]
    record = runtime("sglang", block_size=64, extra_args=paged)
    launcher("sglang").validate_runtime(record)

    args, _ = serve("sglang", record)

    assert values(args, {"--page-size": ""}) == {"--page-size": "64"}


def test_sglang_serve_records_an_operator_set_cap(runtime):
    args, transfer = serve("sglang", runtime("sglang", max_sequences=59))

    assert transfer["max_running_requests_set"] is True
    assert values(args, {"--max-running-requests": ""}) == {"--max-running-requests": "59"}


def test_sglang_serve_with_prefix_caching_off_disables_both_radix_caches(runtime):
    args, _ = serve("sglang", runtime("sglang", prefix_caching=False))

    assert "--disable-radix-cache" in args
    assert "--disaggregation-decode-enable-radix-cache" not in args


@pytest.mark.parametrize(
    ("name", "variables"),
    [
        ("vllm", {"NIXL_HOST_IP", "VLLM_NIXL_SIDE_CHANNEL_HOST", "VLLM_NIXL_SIDE_CHANNEL_PORT",
                  "VLLM_MEDIA_CONNECTOR", "VLLM_MEDIA_URL_ALLOW_REDIRECTS"}),
        ("sglang", {"NARWHAL_SGLANG_BOOTSTRAP_HOST", "NARWHAL_SGLANG_BOOTSTRAP_PORT",
                    "SGLANG_HOST_IP", "SGLANG_DISAGGREGATION_BOOTSTRAP_TIMEOUT"}),
        ("trtllm", {"NARWHAL_TRTLLM_TRANSFER_HOST", "NARWHAL_TRTLLM_TRANSFER_PORT"}),
    ],
)  # fmt: skip
def test_engine_env_advertises_the_side_channel_the_launcher_reads_back(name, variables):
    engine = launcher(name)

    env = engine.engine_env("10.0.0.7", 5600, "")

    assert set(env) == variables
    assert engine.side_channel_address(env) == ("10.0.0.7", 5600)


@pytest.mark.parametrize("name", ["vllm", "sglang", "trtllm"])
def test_engine_env_passes_the_engine_key_in_the_backends_variable(name):
    engine = launcher(name)

    assert engine.engine_env("10.0.0.7", 5600, "secret")[engine.api_key_env] == "secret"


@pytest.mark.parametrize(
    ("bind_host", "bootstrap"),
    [(None, "10.0.0.7"), ("0.0.0.0", "10.0.0.7"), ("::", "10.0.0.7"), ("10.1.0.2", "10.1.0.2")],
)
def test_sglang_bootstrap_listens_on_a_specific_bind_address(bind_host, bootstrap):
    env = launcher("sglang").engine_env("10.0.0.7", 5600, "", bind_host)

    assert env["NARWHAL_SGLANG_BOOTSTRAP_HOST"] == bootstrap
    assert env["SGLANG_HOST_IP"] == "10.0.0.7"


TRTLLM_FLAGS = {"--backend": "pytorch", "--max_seq_len": "4096", "--max_batch_size": "64",
                "--max_num_tokens": "8192", "--num_serve_frontends": "1", "--tokenizer": "/tok",
                "--tensor_parallel_size": "2"}  # fmt: skip


def test_trtllm_serve_starts_trtllm_serve_with_the_launch_defaults(runtime):
    args, transfer = serve("trtllm", runtime("trtllm", tokenizer="/tok"))

    assert args[:5] == ["-m", "launch_engine", "serve", "serve", "/model"]
    assert values(args, TRTLLM_FLAGS) == TRTLLM_FLAGS
    assert "--narwhal_shared_gpu_reserve_mib" not in args
    assert transfer == {"transfer_backend": "UCX", "transceiver_runtime": "CPP", "kv_lease_s": 60}


@pytest.mark.parametrize(
    ("fields", "record", "reserve"),
    [
        pytest.param({"bound_kv_cache": True}, {}, "8192", id="bound"),
        pytest.param({"memory_reserve_mib": 1024}, {"shared_device": {}}, "1024", id="shared"),
    ],
)
def test_trtllm_serve_asks_the_wrapper_to_bound_a_shared_or_bound_cache(
    runtime, fields, record, reserve
):
    args, _ = serve("trtllm", runtime("trtllm", **fields), **record)

    assert value(args, "--narwhal_shared_gpu_reserve_mib") == reserve


@pytest.mark.parametrize(
    ("fields", "transceiver", "cache"),
    [
        pytest.param({}, ("UCX", 60000), {"use_kv_cache_manager_v2": False}, id="defaults"),
        pytest.param({"connector": "nixl", "kv_lease_s": 20, "block_size": 32}, ("NIXL", 20000),
                     {"use_kv_cache_manager_v2": False, "tokens_per_block": 32}, id="configured"),
    ],
)  # fmt: skip
def test_trtllm_config_file_sets_the_transceiver_and_cache(runtime, fields, transceiver, cache):
    record = {"runtime": runtime("trtllm", max_sequences=16, **fields)}

    files, args = launcher("trtllm").config_files(record, "/hook")
    config = json.loads(files["engine.json"])

    assert args == ["--config", "/hook/engine.json"]
    assert config["cache_transceiver_config"] == {
        "backend": transceiver[0],
        "transceiver_runtime": "CPP",
        "kv_transfer_timeout_ms": transceiver[1],
    }
    assert config["kv_cache_config"] == cache
    assert config["cuda_graph_config"] == {"max_batch_size": 16, "enable_padding": True}
    assert config["disable_overlap_scheduler"] is True
    assert config["guided_decoding_backend"] == "xgrammar"


def test_trtllm_guided_decoding_can_be_disabled(runtime):
    record = {"runtime": runtime("trtllm", guided_decoding=False)}

    files, _ = launcher("trtllm").config_files(record, "/hook")

    assert "guided_decoding_backend" not in json.loads(files["engine.json"])


def test_trtllm_attested_configuration_gives_the_router_its_lease(runtime):
    record = {"runtime": runtime("trtllm", kv_lease_s=20)}
    files, args = launcher("trtllm").config_files(record, "/hook")

    lease = load("trtllm").identity.kv_lease({"launch": {"args": args, "config_files": files}})

    assert lease == 20


@pytest.mark.parametrize(
    ("name", "packages", "package"),
    [
        ("vllm", {"vllm": "1", "nixl": "1"}, "nixl"),
        ("vllm", {"vllm": "1", "nixl-rocm": "1"}, "nixl-rocm"),
        ("vllm", {"vllm": "1"}, None),
        ("trtllm", {"tensorrt_llm": "1"}, "tensorrt_llm"),
        ("trtllm", {"torch": "1"}, None),
    ],
)
def test_transfer_package_names_the_pinned_transfer_library(name, packages, package):
    assert launcher(name).transfer_package({"expected_packages": packages}) == package


def test_sglang_transfer_package_accepts_one_cuda_build():
    packages = {"sglang": "1", "mooncake-transfer-engine-cuda13": "0.3"}
    plan = {"connector": {"transfer_backend": "mooncake"}, "expected_packages": packages}

    assert launcher("sglang").transfer_package(plan) == "mooncake-transfer-engine-cuda13"


@pytest.mark.parametrize(
    ("name", "record", "limit"),
    [
        ("vllm", {"max_sequences": 12}, 12),
        ("sglang", {}, 256),
        ("sglang", {"max_sequences": 32}, 32),
        ("trtllm", {}, 64),
    ],
)
def test_sequence_limit_reads_the_runtime_or_the_backend_default(name, record, limit):
    assert launcher(name).sequence_limit(record) == limit


def test_vllm_sequence_limit_requires_max_sequences():
    with pytest.raises(ValueError, match=r"runtime\.max_sequences"):
        launcher("vllm").sequence_limit({})


@pytest.mark.parametrize(
    ("model", "packages", "problem"),
    [
        pytest.param("missing-dir", {}, "model directory", id="no-directory"),
        pytest.param("model.gguf", {}, "vllm-gguf-plugin", id="no-plugin"),
    ],
)
def test_vllm_check_model_rejects_an_unlaunchable_model(tmp_path, model, packages, problem):
    with pytest.raises(ValueError, match=problem):
        launcher("vllm").check_model({"expected_packages": packages}, str(tmp_path / model))
