"""Test the arguments, exit status and refusals of `narwhal-engine`."""

from __future__ import annotations

import json
import subprocess

import pytest

from narwhal.deployment.launch_engine.backend import CacheMeasurement
from narwhal.deployment.launch_engine.cli import capture_backends, main

from .conftest import with_settings, write_checked

CID = "c" * 64


def test_prepare_writes_the_launch_directory_named_by_out(launch_inputs, environ, tmp_path):
    environ(launch_inputs())

    assert main(["prepare", "--out", str(tmp_path / "run")]) == 0

    assert (tmp_path / "run/launch.json").is_file()


def test_prepare_with_json_format_reports_the_created_launch_files(
    launch_inputs, environ, tmp_path, capsys
):
    environ(launch_inputs())

    status = main(["--format", "json", "prepare", "--out", str(tmp_path / "run")])

    result = json.loads(capsys.readouterr().out)
    artifacts = {item["kind"]: item["state"] for item in result["artifacts"]}
    assert (status, result["status"], result["operation"]) == (0, "success", "prepare")
    assert artifacts["launch"] == "created"
    assert artifacts["checked"] == "missing"
    assert result["data"]["runs"] == [str(tmp_path / "run")]


@pytest.mark.parametrize(
    ("env_settings", "cause"),
    [
        ({"NARWHAL_ENGINE_PORT": None}, "NARWHAL_ENGINE_PORT"),
        ({"NARWHAL_ENGINE_IMAGE": "vllm:latest"}, "NARWHAL_ENGINE_IMAGE"),
    ],
    ids=["unset", "invalid"],
)
def test_prepare_fails_with_status_2_for_invalid_inputs(
    launch_inputs, environ, monkeypatch, tmp_path, capsys, env_settings, cause
):
    inputs = launch_inputs(env_settings=env_settings)
    monkeypatch.delenv("NARWHAL_ENGINE_PORT", raising=False)
    environ(inputs)

    status = 0
    try:
        status = main(["prepare", "--out", str(tmp_path / "run")])
    except SystemExit as exit_:
        status = exit_.code

    assert status == 2
    assert cause in capsys.readouterr().err


def test_prepare_fails_with_status_1_when_the_launch_directory_exists(
    launch_inputs, environ, tmp_path, capsys
):
    environ(launch_inputs())
    (tmp_path / "run").mkdir()

    with pytest.raises(SystemExit) as exit_:
        main(["prepare", "--out", str(tmp_path / "run")])

    assert exit_.value.code == 1
    assert "artifact already exists" in capsys.readouterr().err


def test_an_action_fails_with_status_2_when_its_run_does_not_load(tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_:
        main(["check", "--run", str(tmp_path / "missing")])

    assert exit_.value.code == 2
    assert "load run" in capsys.readouterr().err


def run_main(argv):
    """Run `main` and return its exit status."""
    try:
        return main(argv)
    except SystemExit as exit_:
        return exit_.code


@pytest.mark.parametrize(
    ("backend", "argv", "cause"),
    [
        ("container", ["check", "--pod-evidence", "pods"], "runs its check on this host"),
        ("kubernetes", ["check"], "pass it"),
        ("kubernetes", ["start"], "does not apply to a Kubernetes plan"),
        ("kubernetes", ["logs"], "does not apply to a Kubernetes plan"),
        ("native", ["start"], "container-only"),
        ("native", ["measure-cache"], "container-only"),
        ("native", ["capture-cache"], "container-only"),
    ],
)
def test_an_action_refuses_a_plan_of_another_backend(
    prepared, prepared_kubernetes, capsys, backend, argv, cause
):
    run = prepared_kubernetes() if backend == "kubernetes" else prepared(backend=backend)

    status = run_main([argv[0], "--run", str(run), *argv[1:]])

    assert status == 1
    assert cause in capsys.readouterr().err


def test_check_of_a_kubernetes_plan_reads_the_pod_records(prepared_kubernetes, pod_steps):
    run = prepared_kubernetes()
    state = pod_steps(run)

    assert main(["check", "--run", str(run), "--pod-evidence", str(state)]) == 0

    assert json.loads((run / "checked.json").read_text())["backend"] == "kubernetes"


def test_json_format_reports_a_refused_check_as_invalid_input(prepared_kubernetes, capsys):
    run = prepared_kubernetes()
    capsys.readouterr()

    status = main(["check", "--run", str(run), "--format", "json"])

    result = json.loads(capsys.readouterr().out)
    assert (status, result["status"]) == (2, "invalid_input")
    assert "--pod-evidence" in result["errors"][0]["message"]


@pytest.fixture
def sglang_record(record):
    """SGLang launch record without cache events."""
    return with_settings(
        record,
        {
            "runtime": {
                "backend": "sglang",
                "expected_packages": {"sglang": "0.5.0", "mooncake-transfer-engine": "0.3.0"},
                "model_dtype": "bfloat16",
                "kv_cache_dtype": "auto",
                "kv_events": False,
                "decode_cuda_graph_memory_gb": 2,
            }
        },
    )


@pytest.mark.parametrize("action", ["measure-cache", "capture-cache"])
def test_a_cache_action_refuses_an_engine_without_the_capability(
    prepared, sglang_record, capsys, action
):
    run = prepared(base=sglang_record)

    assert run_main([action, "--run", str(run)]) == 1

    err = capsys.readouterr().err
    assert f"SGLang does not support {action}" in err
    assert "vLLM" in err


def test_capture_backends_name_the_engines_that_measure_the_cache():
    assert capture_backends(CacheMeasurement) == ["vLLM"]


@pytest.mark.parametrize(
    "argv",
    [
        ["start", "--run", "r", "--ready-seconds", "0"],
        ["start-shared", "--run", "r", "--ready-seconds", "-1"],
        ["prepare", "--out", "r", "--backend", "docker"],
        ["probe", "--run", "r"],
        [],
    ],
    ids=["start-ready", "shared-ready", "backend", "probe-out", "no-action"],
)
def test_an_argument_error_exits_with_status_2_and_a_usage_message(capsys, argv):
    with pytest.raises(SystemExit) as exit_:
        main(argv)

    assert exit_.value.code == 2
    assert "usage:" in capsys.readouterr().err


def test_help_lists_the_actions_of_every_backend(capsys):
    with pytest.raises(SystemExit) as exit_:
        main(["--help"])

    out = capsys.readouterr().out
    assert exit_.value.code == 0
    for action in ("inspect-host", "prepare", "measure-cache", "capture-cache", "stop-native"):
        assert action in out


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        ("model", "model files changed"),
        ("remote-code", "--trust-remote-code"),
        ("checked", "launch plan changed after its runtime check"),
    ],
)
def test_check_refuses_a_container_plan_before_it_runs_the_image(
    prepared, model_dir, capsys, change, cause
):
    run = prepared()
    if change == "model":
        (model_dir / "extra.bin").write_bytes(b"x")
    elif change == "remote-code":
        (model_dir / "tokenizer_config.json").write_text(json.dumps({"auto_map": {"A": "b"}}))
    else:
        write_checked(run, plan_sha256="0" * 64)

    assert run_main(["check", "--run", str(run)]) == 1

    assert cause in capsys.readouterr().err


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        ("missing", "native model path is missing"),
        ("model", "model files changed"),
        ("checked", "native runtime check differs"),
    ],
)
def test_check_refuses_a_native_plan_before_it_runs_the_runtime(
    prepared, model_dir, capsys, change, cause
):
    run = prepared(backend="native")
    if change == "missing":
        model_dir.rename(model_dir.with_name("moved"))
    elif change == "model":
        (model_dir / "extra.bin").write_bytes(b"x")
    else:
        write_checked(run, python_executable="/usr/bin/python3")

    assert run_main(["check", "--run", str(run)]) == 1

    assert cause in capsys.readouterr().err


def test_logs_refuse_a_record_without_a_container_id(prepared, capsys):
    run = prepared()
    (run / "container.id").write_text("not-an-id\n")

    assert run_main(["logs", "--run", str(run)]) == 1

    assert "container ID" in capsys.readouterr().err


def test_logs_print_the_container_output_with_credentials_redacted(
    prepared, fp, monkeypatch, capsys
):
    run = prepared(env_settings={"NARWHAL_ENGINE_API_KEY": "engine-key"})
    (run / "container.id").write_text(CID + "\n")
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", "router-token")
    fp.register(
        ["docker", "logs", "--tail", "200", CID],
        stdout=b"started with engine-key\nrouter-token accepted\n",
    )
    capsys.readouterr()

    assert main(["logs", "--run", str(run)]) == 0

    assert capsys.readouterr().out == "started with [REDACTED]\n[REDACTED] accepted\n"


def test_logs_report_the_last_line_of_a_failed_docker_logs(prepared, fp, capsys):
    run = prepared()
    (run / "container.id").write_text(CID + "\n")
    fp.register(["docker", "logs", fp.any()], stdout=b"first\nNo such container\n", returncode=1)

    assert run_main(["logs", "--run", str(run)]) == 1

    assert "docker logs exited 1: No such container" in capsys.readouterr().err


def test_logs_report_a_docker_logs_timeout(prepared, fp, capsys):
    run = prepared()
    (run / "container.id").write_text(CID + "\n")

    def time_out(process):
        raise subprocess.TimeoutExpired(process.args, 120)

    fp.register(["docker", "logs", fp.any()], callback=time_out)

    assert run_main(["logs", "--run", str(run)]) == 1

    assert "timed out after 120 seconds" in capsys.readouterr().err
