"""Tests for the runtime checks of each backend and the readers of their output."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from narwhal.backends import load
from narwhal.backends.sglang.runtime import main as sglang_main
from narwhal.backends.trtllm.runtime import main as trtllm_main
from narwhal.deployment.launch_engine.check import CheckContext

TAG = "NARWHAL_IMAGE_RUNTIME="
SERVE_ARGS = ["-m", "api", "--model", "/m", "--host", "h", "--port", "1", "--block-size", "16"]
TORCH_BUILDS = pytest.mark.parametrize(
    ("pin", "installed", "accepted"),
    [
        ("2.13.0", "2.13.0+cu130", True),
        ("2.13.0", "2.14.0+cu130", False),
        ("2.13.0+cu130", "2.13.0+cu130", True),
        ("2.13.0+cu130", "2.13.0+cu129", False),
    ],
    ids=["local-label", "other-release", "labelled-pin", "other-label"],
)


def reader(name):
    """Probe reader of a backend."""
    return load(name).engine_launcher().probe_reader


def vllm_plan(**connector_extra):
    """Launch plan of vLLM with extra connector configuration."""
    return {"connector": {"kv_connector_extra_config": connector_extra}}


def vllm_output(ucx="1.22.0", settings=1, ready=1, runtimes=1, extra=()):
    """Output of a vLLM runtime check."""
    lines = [TAG + json.dumps({"vllm_api_version": "0.30.0", "ucx_version": ucx})] * runtimes
    lines += ["NARWHAL_TOKENIZER_READY=1"] * ready
    lines += ['NARWHAL_CACHE_SETTINGS={"prefix_caching": true, "kv_events": null}'] * settings
    return "\n".join([*lines, *extra])


def test_vllm_probe_result_reads_the_version_cache_settings_and_ucx_version():
    result = reader("vllm").probe_result(vllm_plan(), {}, vllm_output())

    assert (result["version"], result["prefix_caching"]) == ("0.30.0", True)
    assert result["fields"] == {"ucx_version": "1.22.0", "peer_release": True}
    assert result["notes"] == []


@pytest.mark.parametrize(
    ("plan", "output", "problem"),
    [
        pytest.param(vllm_plan(), vllm_output(runtimes=0), "version record", id="no-runtime"),
        pytest.param(vllm_plan(), vllm_output(ready=2), "tokenizer", id="two-confirmations"),
        pytest.param(vllm_plan(), vllm_output(settings=0), "cache setting", id="no-settings"),
        pytest.param(vllm_plan(), vllm_output(ucx=122), "UCX version", id="numeric-ucx"),
        pytest.param({**vllm_plan(), "runtime_pins": {"pin": "a"}},
                     vllm_output(extra=['NARWHAL_GGUF_PLUGIN={"pin": "b"}']), "GGUF", id="plugin"),
    ],
)  # fmt: skip
def test_vllm_probe_result_rejects_a_failed_probe(plan, output, problem):
    with pytest.raises(ValueError, match=problem):
        reader("vllm").probe_result(plan, {}, output)


@pytest.mark.parametrize(
    ("plan", "ucx", "peer_release", "notes"),
    [
        pytest.param(vllm_plan(engine_ttl=60), "1.22.1", True, 1, id="evicting-current-ucx"),
        pytest.param(vllm_plan(engine_ttl=60), "1.21.0", False, 1, id="evicting-old-ucx"),
        pytest.param(vllm_plan(engine_ttl=60), None, False, 1, id="evicting-unknown-ucx"),
        pytest.param(vllm_plan(engine_ttl=60), "dev", False, 1, id="evicting-unreadable-ucx"),
        pytest.param({**vllm_plan(), "cuda_ipc_peers": True}, "1.22.0", False, 1, id="no-ttl"),
        pytest.param({**vllm_plan(engine_ttl=60), "cuda_ipc_peers": False}, "1", True, 0,
                     id="no-peers"),
    ],
)  # fmt: skip
def test_vllm_probe_result_reports_whether_peers_release_a_stopped_engine(
    plan, ucx, peer_release, notes
):
    result = reader("vllm").probe_result(plan, {}, vllm_output(ucx=ucx))

    assert result["fields"]["peer_release"] is peer_release
    assert len(result["notes"]) == notes


@pytest.mark.parametrize(
    ("name", "key"), [("sglang", "sglang_version"), ("trtllm", "tensorrt_llm_version")]
)
def test_launcher_probe_result_reads_the_one_runtime_record(name, key):
    output = "noise\n" + TAG + json.dumps({key: "1.0", "prefix_caching": False, "kv_events": None})

    result = reader(name).probe_result({}, {}, output)

    assert (result["version"], result["prefix_caching"], result["fields"]) == ("1.0", False, {})


@pytest.mark.parametrize("name", ["sglang", "trtllm"])
@pytest.mark.parametrize("count", [0, 2])
def test_launcher_probe_result_rejects_any_other_number_of_records(name, count):
    with pytest.raises(ValueError, match="one runtime record"):
        reader(name).probe_result({}, {}, "\n".join([TAG + "{}"] * count))


def vllm_context(tmp_path, model, environment=None, packages=None):
    """Check context of a vLLM plan for a model configuration."""
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(json.dumps(model))
    plan = {
        "model_dir": str(model_dir),
        "expected_packages": packages or {"vllm": "0.30.0"},
        "connector": {"kv_connector": "NixlConnector"},
        "args": SERVE_ARGS,
    }
    return CheckContext(tmp_path, plan, "image-check.log", environment or {}, "/tok", True)


def test_vllm_runtime_probe_passes_the_plan_to_a_valid_script(tmp_path):
    context = vllm_context(tmp_path, {"layer_types": ["attention"]})

    argv = load("vllm").engine_launcher().runtime_probe(context)

    compile(argv[1], "probe", "exec")
    assert argv[0] == "-c"
    assert json.loads(argv[2]) == {"vllm": "0.30.0"}
    assert json.loads(argv[3]) == {"kv_connector": "NixlConnector"}
    assert argv[6] == "/tok"
    assert json.loads(argv[7]) == ["--model", "/m", "--block-size", "16"]


def test_vllm_runtime_probe_checks_the_ds_layout_of_an_ssm_model(tmp_path):
    context = vllm_context(tmp_path, {"mamba_d_state": 16}, {"VLLM_SSM_CONV_STATE_LAYOUT": "DS"})

    argv = load("vllm").engine_launcher().runtime_probe(context)

    assert json.loads(argv[5]) is True


def test_vllm_runtime_probe_rejects_an_ssm_model_without_the_ds_layout(tmp_path):
    context = vllm_context(tmp_path, {"mamba_d_state": 16})

    with pytest.raises(ValueError, match="VLLM_SSM_CONV_STATE_LAYOUT=DS"):
        load("vllm").engine_launcher().runtime_probe(context)


@pytest.fixture
def trtllm_image(tmp_path, monkeypatch, distribution):
    """Fake image with the tensorrt_llm package and trtllm-serve on the path."""
    distribution("tensorrt_llm", "1.4.0")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    server = bin_dir / "trtllm-serve"
    server.write_text("#!/bin/sh\n")
    server.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    return tmp_path


@pytest.mark.parametrize(
    ("config", "overrides", "reuse"),
    [
        pytest.param({}, [], True, id="engine-default"),
        pytest.param({"kv_cache_config": {"enable_block_reuse": False}}, [], False, id="file"),
        pytest.param({"kv_cache_config": {"enable_block_reuse": False}},
                     ["--set", "kv_cache_config.enable_block_reuse=true"], True, id="override"),
    ],
)  # fmt: skip
def test_trtllm_check_resolves_block_reuse_from_the_config_file_and_overrides(
    trtllm_image, capsys, config, overrides, reuse
):
    path = trtllm_image / "engine.json"
    path.write_text(json.dumps(config))
    arguments = ["serve", "/model", "--config", str(path), *overrides]

    status = trtllm_main(["_check", json.dumps({"tensorrt_llm": "1.4.0"}), json.dumps(arguments)])

    result = reader("trtllm").probe_result({}, {}, capsys.readouterr().out)
    assert status == 0
    assert (result["version"], result["prefix_caching"]) == ("1.4.0", reuse)


@pytest.mark.parametrize(
    ("expected", "arguments", "problem"),
    [
        pytest.param({"tensorrt_llm": "9.9"}, [], "package versions differ", id="version"),
        pytest.param({"tensorrt_llm": "1.4.0"}, ["serve", "/model"], "--config", id="no-config"),
    ],
)
def test_trtllm_check_fails_for_an_image_that_differs_from_the_plan(
    trtllm_image, capsys, expected, arguments, problem
):
    with pytest.raises(SystemExit) as stop:
        trtllm_main(["_check", json.dumps(expected), json.dumps(arguments)])

    assert stop.value.code == 1
    assert problem in capsys.readouterr().err


@TORCH_BUILDS
def test_trtllm_check_matches_the_local_version_label_of_a_pin(
    trtllm_image, distribution, capsys, pin, installed, accepted
):
    distribution("torch", installed)
    expected = {"tensorrt_llm": "1.4.0", "torch": pin}
    config = trtllm_image / "engine.json"
    config.write_text("{}")
    arguments = ["serve", "/model", "--config", str(config)]

    if accepted:
        assert trtllm_main(["_check", json.dumps(expected), json.dumps(arguments)]) == 0
    else:
        with pytest.raises(SystemExit):
            trtllm_main(["_check", json.dumps(expected), json.dumps(arguments)])
        assert "package versions differ" in capsys.readouterr().err


@TORCH_BUILDS
def test_sglang_check_matches_the_local_version_label_of_a_pin(
    distribution, capsys, pin, installed, accepted
):
    distribution("torch", installed)

    with pytest.raises(SystemExit):
        sglang_main(["_check", json.dumps({"torch": pin}), "[]"])

    assert ("package versions differ" in capsys.readouterr().err) is not accepted


@TORCH_BUILDS
def test_vllm_runtime_probe_matches_the_local_version_label_of_a_pin(
    tmp_path, distribution, pin, installed, accepted
):
    site = distribution("torch", installed)
    context = vllm_context(tmp_path, {"layer_types": ["attention"]}, packages={"torch": pin})
    argv = load("vllm").engine_launcher().runtime_probe(context)

    result = subprocess.run(
        [sys.executable, *argv], capture_output=True, text=True, env={"PYTHONPATH": str(site)}
    )

    assert result.returncode != 0
    assert ("image package versions differ" in result.stderr) is not accepted


def test_trtllm_check_fails_without_trtllm_serve(trtllm_image, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(trtllm_image / "empty"))

    with pytest.raises(SystemExit):
        trtllm_main(["_check", json.dumps({"tensorrt_llm": "1.4.0"}), "[]"])

    assert "trtllm-serve" in capsys.readouterr().err


def test_sglang_check_fails_in_an_image_without_sglang(capsys):
    with pytest.raises(SystemExit) as stop:
        sglang_main(["_check", "{}", "[]"])

    assert stop.value.code == 1
    assert "_check" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["vllm", "sglang", "trtllm"])
def test_dev_import_check_passes_when_the_engine_imports(fp, name):
    fp.register([sys.executable, "-c", fp.any()])

    load(name).engine_launcher().check_dev_imports({})


@pytest.mark.parametrize(
    ("name", "returncode", "stderr", "problem"),
    [
        ("sglang", 1, "ModuleNotFoundError", "native SGLang import failed"),
        ("trtllm", 1, "", "native TensorRT-LLM import failed"),
        ("vllm", 0, "Traceback (most recent call last)", "native vLLM/NIXL connector import"),
    ],
)  # fmt: skip
def test_dev_import_check_fails_when_the_engine_import_fails(fp, name, returncode, stderr, problem):
    fp.register([sys.executable, "-c", fp.any()], returncode=returncode, stderr=stderr)

    with pytest.raises(ValueError, match=problem):
        load(name).engine_launcher().check_dev_imports({})
