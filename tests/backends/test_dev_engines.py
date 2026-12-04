"""Tests for the direct llama.cpp start, the vLLM plugin check and the TensorRT-LLM cache hook."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from narwhal.backends import load
from narwhal.backends.trtllm import cache_capture_hook as hook
from narwhal.deployment.provision.direct_start import DirectEngine, NominalFigures

BINARY = Path("/opt/llama/llama-server")
RUNTIME = {"build": 4567, "slots": 4, "context_tokens": 2048, "extra_args": ["--flash-attn", "on"]}


def direct():
    """Direct start of the llama.cpp backend."""
    return load("llamacpp").direct_start()


@pytest.mark.parametrize(
    ("inherited", "path"),
    [({}, "/opt/llama"), ({"LD_LIBRARY_PATH": "/usr/lib"}, "/opt/llama:/usr/lib")],
)
def test_llamacpp_loads_its_libraries_from_beside_the_binary(inherited, path):
    assert direct().environment(BINARY, inherited) == {"LD_LIBRARY_PATH": path}


COMMAND = {"--model": "/m.gguf", "--alias": "m", "--port": "8001", "--ctx-size": "8192",
           "--parallel": "4", "--threads": "3", "--n-gpu-layers": "", "--cache-ram": "0",
           "--slot-save-path": "/slots"}  # fmt: skip


@pytest.mark.parametrize(("accelerated", "layers"), [(True, "all"), (False, "0")])
def test_llamacpp_command_divides_the_context_among_its_slots(accelerated, layers):
    engine = DirectEngine(
        Path("/m.gguf"), "m", "127.0.0.1", 8001, RUNTIME, Path("/slots"), accelerated, 3
    )

    command = direct().command(BINARY, engine)

    assert command[0] == str(BINARY)
    assert {flag: command[command.index(flag) + 1] for flag in COMMAND} == {
        **COMMAND,
        "--n-gpu-layers": layers,
    }
    assert command[-2:] == ["--flash-attn", "on"]
    assert {"--metrics", "--slots", "--no-webui"} <= set(command)


def test_llamacpp_check_returns_the_build_and_commit(fp):
    fp.register([str(BINARY), "--version"], stderr="version: 4567 (build 4567, commit 0abc12f)\n")

    assert direct().check(BINARY, RUNTIME) == "b4567-0abc12f"


@pytest.mark.parametrize(
    ("returncode", "stderr", "problem"),
    [
        pytest.param(0, "(build 4000, commit 0abc12f)", "build 4567; found 4000", id="other-build"),
        pytest.param(1, "a\nlibggml.so: not found\n", "no llama.cpp build: libggml", id="failed"),
        pytest.param(0, "", "no llama.cpp build", id="no-build"),
        pytest.param(
            1,
            "libgomp.so.1: version `GOMP_4.5' not found\n",
            "no llama.cpp build: libgomp.so.1: version",
            id="library-version",
        ),
    ],
)  # fmt: skip
def test_llamacpp_check_rejects_a_binary_of_another_build(fp, returncode, stderr, problem):
    fp.register([str(BINARY), "--version"], stderr=stderr, returncode=returncode)

    with pytest.raises(ValueError, match=problem):
        direct().check(BINARY, RUNTIME)


def test_llamacpp_check_names_a_shared_library_that_the_loader_cannot_open(fp):
    stderr = (
        f"{BINARY}: error while loading shared libraries: libgomp.so.1: "
        "cannot open shared object file: No such file or directory\n"
    )
    fp.register([str(BINARY), "--version"], stderr=stderr, returncode=127)

    with pytest.raises(ValueError, match=r"cannot load the shared library libgomp\.so\.1: install"):
        direct().check(BINARY, RUNTIME)


def test_llamacpp_check_reports_a_binary_that_cannot_run(fp):
    def fail(process):
        raise PermissionError(13, "Permission denied")

    fp.register([str(BINARY), "--version"], callback=fail)

    with pytest.raises(ValueError, match="--version failed"):
        direct().check(BINARY, RUNTIME)


def test_llamacpp_probe_asks_every_slot_for_a_full_length_reply():
    endpoint, body = direct().probe("m")

    assert endpoint == "/v1/completions"
    assert (body["model"], body["max_tokens"]) == ("m", 16)
    assert (body["ignore_eos"], body["cache_prompt"]) == (True, False)
    assert direct().probe_requests(RUNTIME) == 4


def test_llamacpp_figures_convert_the_reply_timings_to_seconds():
    reply = {"timings": {"prompt_per_token_ms": 2.0, "predicted_per_token_ms": 25}}

    assert direct().figures(reply, RUNTIME) == NominalFigures(0.002, 0.025, 8192, 4)


@pytest.mark.parametrize(
    ("timings", "name"),
    [
        ({"predicted_per_token_ms": 25}, "prompt_per_token_ms"),
        ({"prompt_per_token_ms": True, "predicted_per_token_ms": 25}, "prompt_per_token_ms"),
        ({"prompt_per_token_ms": 2.0, "predicted_per_token_ms": 0}, "predicted_per_token_ms"),
    ],
)
def test_llamacpp_figures_require_positive_timings(timings, name):
    with pytest.raises(ValueError, match=f"timings.{name}"):
        direct().figures({"timings": timings}, RUNTIME)


@pytest.fixture
def gguf_plugin(distribution):
    """Installed GGUF plugin package with sources and an extension."""
    package = distribution("vllm-gguf-plugin", "1.0") / "vllm_gguf_plugin"
    (package / "ops").mkdir(parents=True)
    (package / "__init__.py").write_text("VERSION = 1\n")
    (package / "ops" / "kernels.py").write_text("def run():\n    pass\n")
    (package / "_C_gguf.abi3.so").write_bytes(b"\x7fELF")
    return package


def plugin_pins(package):
    """Digests of a GGUF plugin package."""
    return load("vllm").engine_launcher().dev.gguf_plugin_digests(package)


def test_vllm_dev_files_accept_the_qualified_gguf_plugin(gguf_plugin):
    load("vllm").engine_launcher().check_dev_files(plugin_pins(gguf_plugin))


@pytest.mark.parametrize(
    ("changed", "problem"),
    [("ops/kernels.py", "Python sources"), ("_C_gguf.abi3.so", "CUDA extension")],
)
def test_vllm_dev_files_reject_a_changed_gguf_plugin(gguf_plugin, changed, problem):
    pins = plugin_pins(gguf_plugin)
    (gguf_plugin / changed).write_bytes(b"changed")

    with pytest.raises(ValueError, match=problem):
        load("vllm").engine_launcher().check_dev_files(pins)


def test_vllm_dev_files_skip_a_runtime_without_plugin_pins():
    load("vllm").engine_launcher().check_dev_files({})


def manager(name="KVCacheManager", **fields):
    """Fake cache manager with 32 tokens in a block and 64 bytes for each token."""
    fields = {"tokens_per_block": 32, "get_cache_bytes_per_token": lambda self: 64, **fields}
    return type(name, (), fields)()


def test_trtllm_hook_records_the_attention_pages_of_its_rank():
    creator = SimpleNamespace(_mapping=SimpleNamespace(tp_rank=1), _max_seq_len=4096)

    layer = {"layer": "attention", "page_bytes": 2048, "block_tokens": 32, "extra_blocks": 0}
    assert hook.rank_layout(creator, manager()) == {"rank": 1, "layers": [layer]}


@pytest.mark.parametrize(
    "cache",
    [
        manager("MambaHybridCacheManager"),
        manager(linear_attention_metadata=SimpleNamespace(all_recurrent_states_bytes=8)),
    ],
    ids=["mamba", "recurrent-state"],
)
def test_trtllm_hook_reports_a_recurrent_state_it_cannot_size(cache):
    with pytest.raises(hook.Unsupported):
        hook.state_bytes(cache)
