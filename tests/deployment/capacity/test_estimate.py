"""Tests for the first-token budget estimate reported by the deploy commands."""

from __future__ import annotations

import argparse
import json

import pytest

from narwhal import command_results
from narwhal.deployment.capacity.estimate import estimate, priced, workstation_config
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
            "the estimator does not support the layer layout in the model's config.json, so it "
            "counts every layer as full attention; the estimate is an upper bound",
            id="without-state",
        ),
        pytest.param(
            {"mamba_d_state": 128},
            "the estimator does not support the layer layout in the model's config.json, so it "
            "counts every layer as full attention and omits any recurrent state; the estimate "
            "can be too low",
            id="with-state",
        ),
    ],
)
def test_an_estimate_of_an_unsupported_layout_notes_what_it_counts(fields, note):
    found = run("2", CONFIG | fields)

    assert found.notes[1] == note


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
    assert recorded["notes"][0].endswith("the estimate is an upper bound")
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
