"""Tests for the identity, records and model files of a pod engine."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment.attestation_contract import pod_engine
from narwhal.deployment.launch_engine import checkpoint


@pytest.fixture
def inspections(pod_root, engine):
    """Function that writes the inspection records of the engine."""

    def write(records: dict) -> None:
        engine.directory.mkdir(parents=True, exist_ok=True)
        (engine.directory / "inspections.json").write_text(json.dumps(records))

    return write


def test_the_engine_directory_lies_under_the_pod_root(pod_root, engine):
    assert engine.directory == pod_root / "narwhal-engine" / "41-900"
    assert pod_engine.model_config() == pod_root / "model" / "config.json"


def test_require_identity_accepts_the_recorded_process_and_refuses_a_restart(tmp_path, engine):
    pod_engine.write_identity(engine, tmp_path)
    pod_engine.require_identity(engine, tmp_path)
    record = json.loads((tmp_path / pod_engine.IDENTITY_RECORD).read_text())
    (tmp_path / pod_engine.IDENTITY_RECORD).write_text(json.dumps({**record, "pid": 7}))

    with pytest.raises(ValueError, match="pid is 41, not the 7"):
        pod_engine.require_identity(engine, tmp_path)


def test_engine_record_names_the_missing_file(pod_root, engine):
    with pytest.raises(ValueError, match=r"startup\.log is missing"):
        pod_engine.engine_record(engine, "startup.log")


def test_recorded_inspection_returns_the_output_and_keeps_a_log(inspections, engine, tmp_path):
    inspections(
        {"gpus": {"argv": ["nvidia-smi"], "stdout": "GPU 0", "stderr": "", "returncode": 0}}
    )

    output = pod_engine.recorded_inspection(engine, "gpus", ["nvidia-smi"], tmp_path / "gpus.log")

    assert output == "GPU 0"
    assert (tmp_path / "gpus.log").read_text().startswith("GPU 0")


@pytest.mark.parametrize(
    ("record", "named"),
    [
        (None, "recorded no gpus"),
        ({"argv": ["other"], "returncode": 0}, "other arguments"),
        ({"argv": ["nvidia-smi"], "error": "not found"}, "failed: not found"),
        ({"argv": ["nvidia-smi"], "returncode": 9}, "exited 9"),
    ],
    ids=["missing", "other-argv", "error", "status"],
)
def test_recorded_inspection_refuses_a_failed_or_other_inspection(
    inspections, engine, tmp_path, record, named
):
    inspections({"gpus": record} if record else {})

    with pytest.raises(ValueError, match=named):
        pod_engine.recorded_inspection(engine, "gpus", ["nvidia-smi"], tmp_path / "gpus.log")


@pytest.fixture
def model(pod_root):
    """Status digest of a model directory under the pod root."""
    root = pod_root / "model"
    root.mkdir()
    (root / "config.json").write_text("{}")
    return checkpoint.checkpoint_status(root)


def test_require_model_files_accepts_the_hashed_files(model):
    pod_engine.require_model_files({"model_status_sha256": model})


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (lambda root: None, "changed after"),
        (lambda root: (root / "model/config.json").unlink(), "unreadable"),
    ],
    ids=["changed", "unreadable"],
)
def test_require_model_files_refuses_files_that_changed(pod_root, model, change, named):
    change(pod_root)

    with pytest.raises(ValueError, match=named):
        pod_engine.require_model_files({"model_status_sha256": "sha256:other"})


def test_require_model_files_needs_the_recorded_status(model):
    with pytest.raises(ValueError, match="no model file status"):
        pod_engine.require_model_files({})


@pytest.mark.parametrize(
    ("pod_name", "checked", "named"),
    [("", {}, "NARWHAL_POD_NAME is unset"), ("engine-1-0", {}, "no allocated HCA")],
    ids=["no-pod-name", "no-hca"],
)
def test_live_pod_needs_the_pod_name_and_its_hca(monkeypatch, pod_name, checked, named):
    monkeypatch.setenv(pod_engine.POD_NAME_ENV, pod_name)

    with pytest.raises(ValueError, match=named):
        pod_engine.live_pod(checked)
