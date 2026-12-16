"""Tests for the first-token budget estimate reported by the deploy commands."""

from __future__ import annotations

import argparse
import json

import pytest

from narwhal import command_results
from narwhal.deployment.capacity.estimate import estimate, priced, workstation_config
from narwhal.deployment.capacity.feasibility import declares_eight_bit_kv
from tests.deployment.capacity.test_feasibility import CONFIG, ENV


def run(ttft, config=CONFIG, basis=""):
    """Estimate of the test configuration against a TTFT target."""
    arguments = argparse.Namespace(run=None)
    return estimate(arguments, ENV | {"NARWHAL_TTFT_S": ttft}, config, "no model", basis=basis)


def test_a_fitting_estimate_notes_its_message_and_basis(capsys):
    found = run("2", basis="priced from the fleet")

    assert (found.code, found.data["verdict"]) == (None, "fits")
    assert found.notes[1] == "priced from the fleet"
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("fields", "note"),
    [
        pytest.param(
            {"sliding_window": 4096},
            "the estimate does not read the layer layout that the model's config.json names, so "
            "it counts every layer as full attention and gives an upper bound",
            id="without-state",
        ),
        pytest.param(
            {"mamba_d_state": 128},
            "the estimate does not read the layer layout that the model's config.json names, so "
            "it counts every layer as full attention and leaves out any recurrent state, which "
            "can make it low",
            id="with-state",
        ),
    ],
)
def test_an_estimate_of_an_unread_layout_notes_what_it_counts(fields, note):
    found = run("2", CONFIG | fields)

    assert found.notes[1] == note


# A long prompt over TCP, where most of the first-token budget is the KV transfer.
LONG_TCP = {
    "NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp",
    "NARWHAL_TENSOR_PARALLEL_SIZE": "8",
    "NARWHAL_CALIBRATION_INPUT_TOKENS": "8192",
    "NARWHAL_TTFT_S": "1.45",
}


@pytest.mark.parametrize(
    ("launch", "verdict"),
    [({}, "exceeds"), ({"NARWHAL_KV_CACHE_DTYPE": "fp8"}, "fits")],
    ids=["auto", "fp8"],
)
def test_fp8_kv_cache_fits_target_auto_exceeds(tmp_path, launch, verdict):
    arguments = argparse.Namespace(run=tmp_path)

    found = estimate(arguments, ENV | LONG_TCP | launch, CONFIG, "no model")

    assert found.data["verdict"] == verdict


@pytest.mark.parametrize(
    "quantization",
    [{"kv_cache_quant_algo": "FP8"}, {"kv_cache_scheme": {"num_bits": 8, "type": "float"}}],
    ids=["quant-algo", "scheme"],
)
def test_auto_kv_cache_notes_checkpoint_8_bit_cache(quantization):
    config = CONFIG | {"quantization_config": quantization}
    env = ENV | {"NARWHAL_TTFT_S": "2", "NARWHAL_KV_CACHE_DTYPE": "fp8"}

    found = run("2", config)
    priced = estimate(argparse.Namespace(run=None), env, config, "no model")

    assert found.notes[1].startswith(
        "narwhal prices KV at the 2-byte model width while the spec.engines.launch entry "
        "NARWHAL_KV_CACHE_DTYPE is auto"
    )
    assert len(priced.notes) == 1


def test_a_close_estimate_warns_on_stderr(capsys):
    found = run("0.8")

    assert found.code is None
    assert found.notes[0].startswith("warning: ")
    assert "deploy plan: warning:" in capsys.readouterr().err


def test_an_exceeding_estimate_fails_the_gate(tmp_path, capsys):
    arguments = argparse.Namespace(run=tmp_path)

    found = estimate(arguments, ENV | {"NARWHAL_TTFT_S": "0.5"}, CONFIG, "no model")

    assert (found.code, found.data["verdict"]) == (1, "exceeds")
    assert "cannot fit slo.ttft_s" in capsys.readouterr().err


def test_an_exceeding_estimate_records_its_notes(tmp_path, monkeypatch, capsys):
    recorded = {}
    monkeypatch.setattr(command_results, "set_data", recorded.update)
    arguments = argparse.Namespace(run=tmp_path)
    config = CONFIG | {"sliding_window": 4096}

    estimate(arguments, ENV | {"NARWHAL_TTFT_S": "0.5"}, config, "no model", basis="the fleet")

    assert recorded["notes"][1:] == ["the fleet"]
    assert recorded["notes"][0].endswith("gives an upper bound")
    assert f"Note: {recorded['notes'][0]}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("config", "note"),
    [
        pytest.param(None, "no model", id="no-config"),
        pytest.param({"hidden_size": 8}, "has no num_hidden_layers", id="missing-field"),
    ],
)
def test_an_unpriceable_configuration_returns_only_a_note(config, note):
    found = run("2", config)

    assert found.data is None
    assert note in found.notes[0]


def test_priced_names_the_gpu_count_and_transport():
    assert "4 GPUs on the engine with the fewest, and KV over ucx_rdma" in priced(
        ENV | {"NARWHAL_TENSOR_PARALLEL_SIZE": "4"}, "from the fleet"
    )


@pytest.mark.parametrize("named", ["directory", "file"])
def test_workstation_config_reads_a_directory_or_its_config_file(tmp_path, named):
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    argument = tmp_path if named == "directory" else tmp_path / "config.json"

    assert workstation_config(str(argument)) == CONFIG


@pytest.mark.parametrize(
    ("content", "match"),
    [(None, "no config.json"), ("{", "is not JSON"), ("[]", "holds no model configuration")],
    ids=["missing", "malformed", "not-object"],
)
def test_workstation_config_refuses_an_unreadable_configuration(tmp_path, content, match):
    if content is not None:
        (tmp_path / "config.json").write_text(content)

    with pytest.raises(ValueError, match=f"--model {tmp_path}: .*{match}"):
        workstation_config(str(tmp_path))


@pytest.mark.parametrize(
    ("text", "declared"),
    [
        (json.dumps({"quantization": {"quant_algo": "FP8", "kv_cache_quant_algo": "FP8"}}), True),
        ("{}", False),
        ("[]", False),
        ("not JSON", False),
    ],
    ids=["fp8-kv-cache", "no-quantization-block", "not-an-object", "not-json"],
)
def test_workstation_config_reads_the_quantization_file_beside_it(tmp_path, text, declared):
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    (tmp_path / "hf_quant_config.json").write_text(text)

    assert declares_eight_bit_kv(workstation_config(str(tmp_path))) is declared


@pytest.mark.parametrize(
    "write",
    [
        lambda path: path.mkdir(),
        lambda path: path.write_bytes(b"\xff\xfe{}"),
        lambda path: path.write_text(json.dumps({"quantization": None})),
    ],
    ids=["directory", "not-utf-8", "null-block"],
)
def test_workstation_config_ignores_unusable_quantization_file(tmp_path, write):
    config = CONFIG | {"quantization_config": {"kv_cache_scheme": {"num_bits": 8}}}
    (tmp_path / "config.json").write_text(json.dumps(config))
    write(tmp_path / "hf_quant_config.json")

    assert workstation_config(str(tmp_path)) == config


@pytest.mark.parametrize(
    ("own", "beside"),
    [
        ({"kv_cache_scheme": {"num_bits": 8}}, {"quant_algo": "FP8", "kv_cache_quant_algo": None}),
        ({"quant_method": "modelopt"}, {"quant_algo": "FP8", "kv_cache_quant_algo": "FP8"}),
        (None, {"quant_algo": "FP8", "kv_cache_quant_algo": "FP8"}),
    ],
    ids=["config-json", "quantization-file", "null-config-json"],
)
def test_workstation_config_reads_kv_cache_from_either_file(tmp_path, own, beside):
    (tmp_path / "config.json").write_text(json.dumps(CONFIG | {"quantization_config": own}))
    (tmp_path / "hf_quant_config.json").write_text(json.dumps({"quantization": beside}))

    assert declares_eight_bit_kv(workstation_config(str(tmp_path)))


@pytest.mark.parametrize(
    ("config", "beside"),
    [
        (
            CONFIG | {"quantization_config": {"kv_cache_quant_algo": None}},
            {"kv_cache_quant_algo": "FP8"},
        ),
        (
            CONFIG | {"quantization_config": {"kv_cache_quant_algo": "FP8"}},
            {"kv_cache_quant_algo": None},
        ),
        (
            {"text_config": CONFIG, "quantization_config": {"kv_cache_scheme": {"num_bits": 8}}},
            {"quant_algo": "FP8"},
        ),
    ],
    ids=["null-in-config-json", "null-in-quantization-file", "multimodal"],
)
def test_workstation_config_keeps_8_bit_kv_cache_from_either_file(tmp_path, config, beside):
    (tmp_path / "config.json").write_text(json.dumps(config))
    (tmp_path / "hf_quant_config.json").write_text(json.dumps({"quantization": beside}))

    assert declares_eight_bit_kv(workstation_config(str(tmp_path)))


def test_workstation_config_keeps_non_object_quantization_config(tmp_path):
    config = CONFIG | {"quantization_config": "fp8"}
    (tmp_path / "config.json").write_text(json.dumps(config))
    (tmp_path / "hf_quant_config.json").write_text(
        json.dumps({"quantization": {"kv_cache_quant_algo": "FP8"}})
    )

    assert workstation_config(str(tmp_path)) == config
