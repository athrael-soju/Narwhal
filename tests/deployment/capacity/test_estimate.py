"""Tests for the first-token budget estimate reported by the deploy commands."""

from __future__ import annotations

import argparse
import json

import pytest

from narwhal import command_results
from narwhal.deployment.capacity import estimate as estimate_module
from narwhal.deployment.capacity.estimate import estimate, priced, workstation_config
from narwhal.profiling.calibration import SCHEMA
from tests.deployment.capacity.test_feasibility import CONFIG, ENV, ONE_HOST, calibration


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


ATTEMPT = "stages/calibrate/attempt-1"


@pytest.fixture
def calibrated_run(tmp_path, monkeypatch):
    """Function that writes a run directory whose calibrate stage left a calibration."""

    def write(stage="passed", fields=None):
        record = {"stages": {"calibrate": {"status": stage, "directory": ATTEMPT}}}
        monkeypatch.setattr(estimate_module.run_record, "read", lambda directory: record)
        document = {
            "schema": SCHEMA,
            "schema_version": 1,
            "status": "complete",
            "engine_urls": {"n1": "http://a:8001", "n2": "http://a:8002"},
            **calibration((512, 512, 0.55), (2048, 2048, 0.56)),
            **(fields or {}),
        }
        host = tmp_path / ATTEMPT / "host"
        host.mkdir(parents=True)
        (host / "first-token-calibration.json").write_text(json.dumps(document))
        return tmp_path

    return write


def one_host(directory):
    """Verdict of the one-host estimate at a TTFT target that the measured term fits."""
    arguments = argparse.Namespace(run=directory)
    env = ONE_HOST | {"NARWHAL_TTFT_S": "0.9"}
    return estimate(arguments, env, CONFIG, "no model").data["verdict"]


def test_a_one_host_estimate_prices_the_calibration_of_its_run(calibrated_run):
    assert one_host(calibrated_run()) == "fits"


@pytest.mark.parametrize(
    ("stage", "fields"),
    [
        ("failed", {}),
        ("passed", {"status": "incomplete"}),
        ("passed", {"engine_urls": {"n1": "http://a:8001"}}),
        ("passed", {"schema_version": 2}),
    ],
    ids=["stage-failed", "incomplete", "other-engines", "other-schema"],
)
def test_a_one_host_estimate_keeps_the_constant_without_a_matching_calibration(
    calibrated_run, stage, fields
):
    assert one_host(calibrated_run(stage, fields)) == "close"


def test_a_one_host_estimate_without_a_run_record_keeps_the_constant(tmp_path):
    assert one_host(tmp_path) == "close"
