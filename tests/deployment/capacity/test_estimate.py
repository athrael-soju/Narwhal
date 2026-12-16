"""Tests for the first-token budget estimate reported by the deploy commands."""

from __future__ import annotations

import argparse
import json

import pytest

from narwhal import command_results
from narwhal.deployment.capacity.estimate import estimate, priced, workstation_config
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.pipeline.deploy_graph import DEPLOY_GRAPH
from narwhal.deployment.pipeline.runner.contract import Input
from narwhal.files import regular_file_digest
from narwhal.profiling.calibration import SCHEMA
from tests.deployment.capacity.test_feasibility import CONFIG, ENV, ONE_HOST_ENV, calibration
from tests.deployment.pipeline.test_run_record import DIGEST, KEYED, stage_entry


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


@pytest.mark.parametrize(
    ("env", "kv"),
    [
        ({}, "KV over ucx_rdma"),
        (ONE_HOST_ENV, "KV between the GPUs of one host"),
        (ONE_HOST_ENV | {"NARWHAL_TRANSFER_TRANSPORT": "ucx_rdma"}, "KV over ucx_rdma"),
    ],
    ids=["two-hosts", "one-host", "one-host-rdma"],
)
def test_priced_names_the_gpu_count_and_transfer_path(env, kv):
    found = priced(ENV | env | {"NARWHAL_TENSOR_PARALLEL_SIZE": "4"}, "from the fleet")

    assert f"4 GPUs on the engine with the fewest, and {kv}" in found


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
MODEL = {"NARWHAL_ENGINE_MODEL_NAME": "test-model"}
INPUTS = {
    name: Input.value(name, "test")
    for name in ("calibration", "calibration_method", "destinations", "discovery")
}


def record(entry):
    """Run record body whose only stage is the given calibrate entry."""
    return {
        "run_id": "a" * 32,
        "target": "ssh",
        "narwhal_version": "1.0.0",
        "revision": "rev-1",
        "graph_sha256": DIGEST,
        "created_at": 1.0,
        "updated_at": 2.0,
        "lock": None,
        "stale_locks": [],
        "inputs": {"config": {"digest": KEYED, "source": "fleet.yaml"}},
        "until": None,
        "stages": {"calibrate": entry},
    }


@pytest.fixture
def calibrated_run(tmp_path):
    """Function that writes a run directory whose calibrate stage left a calibration."""

    def write(fields=None, entry=None):
        secret = run_record.salt(tmp_path)
        document = {
            "schema": SCHEMA,
            "schema_version": 1,
            "status": "complete",
            "model": "test-model",
            "engine_urls": {"n1": "http://a:8001", "n2": "http://a:8002"},
            **calibration((512, 512, 0.55), (2048, 2048, 0.56)),
            **(fields or {}),
        }
        path = tmp_path / ATTEMPT / "host" / "first-token-calibration.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(document))
        path.chmod(0o600)
        output = {
            "path": f"{ATTEMPT}/host/first-token-calibration.json",
            "hmac_sha256": run_record.keyed(secret, "sha256:" + regular_file_digest(path)),
            "size": path.stat().st_size,
            "mode": "0600",
        }
        digests = {name: run_record.keyed(secret, found.digest) for name, found in INPUTS.items()}
        recorded = stage_entry() | {
            "stage": "calibrate",
            "directory": ATTEMPT,
            "definition": DEPLOY_GRAPH.definition("calibrate"),
            "input_digests": digests | {"binding[engine-1]": DIGEST},
            "outputs": [output],
            "products": {},
            **(entry or {}),
        }
        run_record.write(tmp_path, record(recorded))
        return tmp_path

    return write


def one_host(directory, env=None, inputs=INPUTS):
    """First-token deadline of the one-host estimate of a run directory."""
    arguments = argparse.Namespace(run=directory)
    env = ONE_HOST_ENV | {"NARWHAL_TTFT_S": "0.9"} | (env or {})
    return estimate(arguments, env, CONFIG, "no model", inputs=inputs).data["deadline_s"]


# The worst candidate deadline at the longest length, and the 3 GB/s constant's deadline.
MEASURED, CONSTANT = 0.56, pytest.approx(0.6673, abs=1e-4)


@pytest.mark.parametrize("env", [{}, MODEL], ids=["unnamed-model", "same-model"])
def test_a_one_host_estimate_prices_the_calibration_of_its_run(calibrated_run, env):
    assert one_host(calibrated_run(), env) == pytest.approx(MEASURED)


@pytest.mark.parametrize(
    ("fields", "env"),
    [
        ({"status": "incomplete"}, {}),
        ({"engine_urls": {"n1": "http://a:8001"}}, {}),
        ({"schema": "other"}, {}),
        ({"schema_version": 2}, {}),
        ({"model": "other-model"}, MODEL),
        ({"engine_urls": None}, {}),
    ],
    ids=[
        "incomplete",
        "other-engines",
        "other-schema",
        "other-schema-version",
        "other-model",
        "malformed",
    ],
)
def test_a_one_host_estimate_keeps_the_constant_without_a_matching_calibration(
    calibrated_run, fields, env
):
    assert one_host(calibrated_run(fields), env) == CONSTANT


@pytest.mark.parametrize(
    ("entry", "inputs", "edited"),
    [
        ({"status": "running", "ended_at": None}, INPUTS, False),
        ({"definition": DIGEST}, INPUTS, False),
        ({}, INPUTS | {"discovery": Input.value("other", "test")}, False),
        ({}, INPUTS, True),
        ({}, None, False),
    ],
    ids=["stage-running", "other-definition", "changed-input", "edited-file", "no-inputs"],
)
def test_a_one_host_estimate_keeps_the_constant_where_the_run_would_recalibrate(
    calibrated_run, entry, inputs, edited
):
    directory = calibrated_run(entry=entry)
    if edited:
        path = directory / ATTEMPT / "host" / "first-token-calibration.json"
        path.write_text(path.read_text() + " ")

    assert one_host(directory, inputs=inputs) == CONSTANT


def test_a_one_host_estimate_without_a_run_record_keeps_the_constant(tmp_path):
    assert one_host(tmp_path) == CONSTANT


def test_a_one_host_rdma_estimate_ignores_the_calibration_of_its_run(
    calibrated_run, tmp_path_factory
):
    env = ONE_HOST_ENV | {"NARWHAL_TRANSFER_TRANSPORT": "ucx_rdma", "NARWHAL_TTFT_S": "60"}
    empty = tmp_path_factory.mktemp("empty")

    with_run = estimate(
        argparse.Namespace(run=calibrated_run()), env, CONFIG, "no model", inputs=INPUTS
    )
    without = estimate(argparse.Namespace(run=empty), env, CONFIG, "no model", inputs=INPUTS)

    assert with_run.data == without.data
