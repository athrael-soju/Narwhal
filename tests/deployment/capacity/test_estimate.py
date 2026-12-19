"""Tests for the first-token budget estimate reported by the deploy commands."""

from __future__ import annotations

import argparse
import json
import os

import pytest

from narwhal import command_results
from narwhal.deployment.capacity.estimate import estimate, priced, workstation_config
from narwhal.deployment.capacity.feasibility import declares_eight_bit_kv
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.pipeline.deploy_graph import DEPLOY_GRAPH
from narwhal.deployment.pipeline.runner.contract import Input
from narwhal.files import regular_file_digest
from narwhal.profiling.calibration import SCHEMA
from narwhal.profiling.model import nominal_profile
from narwhal.profiling.store import ProfileStore
from tests.deployment.capacity.test_feasibility import (
    B200_FLEET,
    CONFIG,
    ENV,
    HYBRID_27B,
    ONE_HOST_ENV,
    calibration,
)


def run(ttft, config=CONFIG, basis=""):
    """Estimate of the test configuration against a TTFT target."""
    arguments = argparse.Namespace(run=None)
    return estimate(arguments, ENV | {"NARWHAL_TTFT_S": ttft}, config, "no model", basis=basis)


@pytest.mark.parametrize(("nvlink", "verdict"), [(False, "exceeds"), (True, "close")])
def test_a_first_plan_of_a_b200_fleet_prices_the_kv_transfer_of_its_host(tmp_path, nvlink, verdict):
    arguments = argparse.Namespace(run=tmp_path)

    found = estimate(
        arguments, B200_FLEET, HYBRID_27B, "no model", gpu="NVIDIA B200", nvlink=nvlink
    )

    assert (found.data["verdict"], found.data["nvlink"]) == (verdict, nvlink)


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
def test_long_tcp_prompt_fits_only_with_fp8_kv_cache(tmp_path, launch, verdict):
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


@pytest.mark.parametrize(
    ("env", "kv"),
    [
        ({}, "KV over ucx_rdma"),
        (ONE_HOST_ENV, "KV between the GPUs of one host"),
        (ONE_HOST_ENV | {"NARWHAL_TRANSFER_TRANSPORT": "ucx_rdma"}, "KV over ucx_rdma"),
        (ENV | {"NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp"}, "KV over ucx_tcp"),
    ],
    ids=["two-hosts", "one-host", "one-host-rdma", "two-hosts-tcp"],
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


CALIBRATION_FILE = f"{ATTEMPT}/host/first-token-calibration.json"
FLEET_FILE = f"{ATTEMPT}/host/fleet.json"
DIGEST = "sha256:" + "0" * 64


def record(entry, target, name="calibrate"):
    """Run record body whose only stage is the given entry of a stage, calibrate by default."""
    lists = ("live_outputs", "processes", "jobs", "stale_jobs", "reasons")
    stage = {name: [] for name in lists}
    stage |= {"products": {}, "observed_at": {}, "job_uids": {}, "scope": "W", "instance": ""}
    stage |= dict.fromkeys(("command", "failure", "invalidation", "reused"), None)
    stage |= {"stage": name, "status": "passed", "attempt": 1}
    stage |= {"started_at": 1.0, "ended_at": 2.0}
    return {
        "run_id": "a" * 32,
        "target": target,
        "narwhal_version": "1.0.0",
        "revision": "rev-1",
        "graph_sha256": DIGEST,
        "created_at": 1.0,
        "updated_at": 2.0,
        "lock": None,
        "stale_locks": [],
        "inputs": {},
        "until": None,
        "stages": {name: stage | entry},
    }


@pytest.fixture
def calibrated_run(tmp_path):
    """Function that writes a run directory whose calibrate stage left a calibration."""

    def write(fields=None, entry=None, target="ssh"):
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
        (tmp_path / ATTEMPT / "host").mkdir(parents=True)
        (tmp_path / CALIBRATION_FILE).write_text(json.dumps(document))
        (tmp_path / FLEET_FILE).write_text("{}")
        outputs = []
        for name in (CALIBRATION_FILE, FLEET_FILE):
            path = tmp_path / name
            path.chmod(0o600)
            digest = run_record.keyed(secret, "sha256:" + regular_file_digest(path))
            outputs.append(
                {"path": name, "hmac_sha256": digest, "size": path.stat().st_size, "mode": "0600"}
            )
        digests = {name: run_record.keyed(secret, found.digest) for name, found in INPUTS.items()}
        recorded = {
            "directory": ATTEMPT,
            "definition": DEPLOY_GRAPH.definition("calibrate"),
            "input_digests": digests | {"binding[engine-1]": DIGEST},
            "outputs": outputs,
            **(entry or {}),
        }
        run_record.write(tmp_path, record(recorded, target))
        return tmp_path

    return write


def one_host(directory, env=None, inputs=INPUTS):
    """First-token deadline that `estimate` returns on one host for a run directory."""
    arguments = argparse.Namespace(run=directory)
    env = ONE_HOST_ENV | {"NARWHAL_TTFT_S": "0.9"} | (env or {})
    return estimate(arguments, env, CONFIG, "no model", inputs=inputs).data["deadline_s"]


# The worst candidate deadline at the longest length, and the deadline at the 3 GB/s constant.
MEASURED, CONSTANT = 0.56, pytest.approx(0.6673, abs=1e-4)


@pytest.mark.parametrize("env", [{}, MODEL], ids=["unnamed-model", "same-model"])
def test_one_host_estimate_prices_run_calibration(calibrated_run, env):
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
def test_one_host_estimate_keeps_constant_without_matching_calibration(calibrated_run, fields, env):
    assert one_host(calibrated_run(fields), env) == CONSTANT


def appended(directory):
    """Add a byte to the calibration file of a run directory."""
    path = directory / CALIBRATION_FILE
    path.write_text(path.read_text() + " ")


def rewritten(directory):
    """Change a candidate deadline in the calibration file and keep its size."""
    path = directory / CALIBRATION_FILE
    path.write_text(path.read_text().replace("0.56", "0.96"))


def linked(directory):
    """Replace the calibration file of a run directory with a link to a copy."""
    path = directory / CALIBRATION_FILE
    path.rename(path.with_name("copy.json"))
    path.symlink_to("copy.json")


def unstaged(directory):
    """Drop every stage entry from the run record of a run directory."""
    record = run_record.read(directory)
    record["stages"] = {}
    run_record.write(directory, record)


def doubled(directory):
    """List a stale copy of a recorded calibrate output before the current one."""
    record = run_record.read(directory)
    outputs = record["stages"]["calibrate"]["outputs"]
    outputs.insert(0, {**outputs[-1], "size": outputs[-1]["size"] + 1})
    run_record.write(directory, record)


def emptied(directory):
    """Replace the calibration file of a run directory with an empty directory."""
    path = directory / CALIBRATION_FILE
    path.unlink()
    path.mkdir()


def piped(directory):
    """Replace the calibration file of a run directory with a named pipe."""
    path = directory / CALIBRATION_FILE
    path.unlink()
    os.mkfifo(path, 0o600)


@pytest.mark.parametrize(
    ("entry", "target", "inputs", "change"),
    [
        pytest.param({"status": "running", "ended_at": None}, "ssh", INPUTS, None, id="running"),
        pytest.param({"definition": DIGEST}, "ssh", INPUTS, None, id="other-definition"),
        *(
            pytest.param(
                {}, "ssh", INPUTS | {name: Input.value(0, "test")}, None, id=name.replace("_", "-")
            )
            for name in sorted(INPUTS)
        ),
        pytest.param({}, "ssh", INPUTS, appended, id="edited-file"),
        pytest.param({}, "ssh", INPUTS, rewritten, id="same-size-edit"),
        pytest.param({}, "ssh", INPUTS, linked, id="symlink"),
        pytest.param({}, "ssh", INPUTS, piped, id="pipe"),
        pytest.param({}, "ssh", INPUTS, emptied, id="directory"),
        pytest.param({}, "ssh", INPUTS, doubled, id="stale-duplicate"),
        pytest.param({}, "ssh", INPUTS, unstaged, id="no-calibrate-stage"),
        pytest.param(
            {}, "ssh", INPUTS, lambda run: (run / "run.salt").chmod(0o644), id="open-salt"
        ),
        pytest.param(
            {}, "ssh", INPUTS, lambda run: (run / FLEET_FILE).write_text("[]"), id="other-output"
        ),
        pytest.param(
            {}, "ssh", INPUTS, lambda run: (run / CALIBRATION_FILE).chmod(0o644), id="other-mode"
        ),
        pytest.param({}, "ssh", INPUTS, lambda run: (run / "run.salt").unlink(), id="no-salt"),
        pytest.param({}, "kubernetes", INPUTS, None, id="kubernetes-run"),
        pytest.param({}, "ssh", None, None, id="no-inputs"),
    ],
)
def test_one_host_estimate_keeps_constant_if_runner_would_recalibrate(
    calibrated_run, entry, target, inputs, change
):
    directory = calibrated_run(entry=entry, target=target)
    if change is not None:
        change(directory)

    assert one_host(directory, inputs=inputs) == CONSTANT


def test_one_host_estimate_without_run_record_keeps_constant(tmp_path):
    assert one_host(tmp_path) == CONSTANT


PROFILES_FILE = "stages/profile/attempt-1/host/profiles.json"
PROFILE_INPUTS = {
    name: Input.value(name, "test")
    for name in ("destinations", "discovery", "profile_method", "profiling")
}
# Seconds per prompt token of each engine's profile.
PREFILL_TOKEN_S = {"n1": 1e-4, "n2": 2e-4}


@pytest.fixture
def profiled_run(tmp_path):
    """Function that writes a run directory whose profile stage left profiles of some engines."""

    def write(iids=("n1", "n2")):
        secret = run_record.salt(tmp_path)
        path = tmp_path / PROFILES_FILE
        store = ProfileStore(path)
        for iid in iids:
            store.put(
                nominal_profile(
                    iid,
                    prefill_token_s=PREFILL_TOKEN_S[iid],
                    token_interval_s=0.02,
                    kv_capacity_tokens=100000,
                    max_requests=8,
                )
            )
        path.chmod(0o600)
        digest = run_record.keyed(secret, "sha256:" + regular_file_digest(path))
        output = {"path": PROFILES_FILE, "hmac_sha256": digest, "size": path.stat().st_size}
        recorded = {
            "directory": "stages/profile/attempt-1",
            "definition": DEPLOY_GRAPH.definition("profile"),
            "input_digests": {
                name: run_record.keyed(secret, found.digest)
                for name, found in PROFILE_INPUTS.items()
            },
            "outputs": [output | {"mode": "0600"}],
        }
        run_record.write(tmp_path, record(recorded, "ssh", "profile"))
        return tmp_path

    return write


def profiled(directory, inputs=PROFILE_INPUTS):
    """Estimate data of a B200 fleet for a run directory."""
    arguments = argparse.Namespace(run=directory)
    return estimate(arguments, ENV, CONFIG, "no model", inputs=inputs, gpu="NVIDIA B200").data


def test_an_estimate_prices_prefill_with_the_profiles_the_runner_would_reuse(profiled_run):
    found = profiled(profiled_run())

    assert found["prefill_source"] == "profile"
    assert found["prefill_s"] == pytest.approx(2048 * PREFILL_TOKEN_S["n2"])


@pytest.mark.parametrize(
    ("iids", "inputs", "change"),
    [
        pytest.param(("n1",), PROFILE_INPUTS, None, id="engine-without-profile"),
        pytest.param(
            ("n1", "n2"),
            PROFILE_INPUTS | {"profiling": Input.value(0, "test")},
            None,
            id="changed-input",
        ),
        pytest.param(("n1", "n2"), None, None, id="no-inputs"),
        pytest.param(
            ("n1", "n2"),
            PROFILE_INPUTS,
            lambda run: (run / PROFILES_FILE).write_text("{}"),
            id="edited-file",
        ),
    ],
)
def test_an_estimate_without_profiles_to_reuse_prices_prefill_for_the_gpu(
    profiled_run, iids, inputs, change
):
    directory = profiled_run(iids)
    if change is not None:
        change(directory)

    assert profiled(directory, inputs)["prefill_source"] == "gpu_model"


@pytest.mark.parametrize(
    "env",
    [
        ONE_HOST_ENV | {"NARWHAL_TRANSFER_TRANSPORT": "ucx_rdma"},
        ENV | {"NARWHAL_TRANSFER_TRANSPORT": "ucx_tcp"},
    ],
    ids=["one-host-rdma", "two-hosts-tcp"],
)
def test_estimate_off_one_host_tcp_ignores_run_calibration(calibrated_run, tmp_path_factory, env):
    env = env | {"NARWHAL_TTFT_S": "60"}
    empty = tmp_path_factory.mktemp("empty")

    with_run = estimate(
        argparse.Namespace(run=calibrated_run()), env, CONFIG, "no model", inputs=INPUTS
    )
    without = estimate(argparse.Namespace(run=empty), env, CONFIG, "no model", inputs=INPUTS)

    assert with_run.data == without.data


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
def test_workstation_config_reads_quantization_file_beside_it(tmp_path, text, declared):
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
