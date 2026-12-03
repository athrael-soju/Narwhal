"""Test the steps of a Kubernetes engine pod."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from narwhal.deployment.launch_engine import pod

from .conftest import HCA, POD_UID, container_command


@pytest.fixture
def pod_run(prepared_kubernetes, pod_root):
    """Prepare a Kubernetes launch and write its pod files."""
    run = prepared_kubernetes()
    return run, pod_root(run)


def runtime_check_argv(run):
    """Read the pod step arguments of the runtime-check container."""
    command = container_command(run, "runtime-check")
    return command[command.index("runtime-check") :]


def serve_argv(run):
    """Read the pod step arguments of the engine container."""
    command = container_command(run, "engine")
    return command[command.index("serve") :]


def record(state, name):
    """Read a pod record from the state directory."""
    return json.loads((state / name).read_text())


def test_the_checkpoint_step_records_the_model_tree_and_passes(pod_run, own_uid):
    run, state = pod_run

    assert pod.main(["checkpoint", str(own_uid)]) == 0

    checkpoint = record(state, pod.CHECKPOINT_RECORD)
    assert checkpoint["pod_uid"] == POD_UID
    assert (
        checkpoint["model_tree_sha256"]
        == json.loads((run / "launch.json").read_text())["model_tree_sha256"]
    )
    assert checkpoint["file_count"] == 3


@pytest.mark.parametrize(
    ("change", "cause"),
    [("add", "differ from the launch plan"), ("remove-config", "checkpoint inspection failed")],
)
def test_the_checkpoint_step_fails_for_other_model_files(pod_run, own_uid, capsys, change, cause):
    _, state = pod_run
    model = pod.local(pod.MODEL)
    if change == "add":
        (model / "extra.bin").write_bytes(b"x")
    else:
        (model / "config.json").unlink()

    assert pod.main(["checkpoint", str(own_uid)]) == 1

    assert cause in capsys.readouterr().err
    assert record(state, pod.CHECKPOINT_RECORD)["pod_uid"] == POD_UID


def test_the_runtime_check_records_the_verdict_of_a_passing_probe(pod_run, passing_probe):
    run, state = pod_run

    assert pod.main(runtime_check_argv(run)) == 0

    runtime = record(state, pod.RUNTIME_RECORD)
    assert runtime["returncode"] == 0
    assert runtime["verdict"]["evidence"]["engine_version"] == "0.11.0"
    assert runtime["transfer_device"]["ucx_net_devices"] == f"{HCA}:1"
    assert passing_probe.calls[0][0] == sys.executable


@pytest.mark.parametrize(
    ("output", "returncode", "cause"),
    [
        ("", 3, "exited 3"),
        ("NARWHAL_TOKENIZER_READY=1", 0, "runtime version record"),
    ],
    ids=["exit", "verdict"],
)
def test_the_runtime_check_fails_for_a_failing_probe(
    pod_run, fp, capsys, output, returncode, cause
):
    run, state = pod_run
    fp.register([sys.executable, "-c", fp.any()], stdout=output, returncode=returncode)

    assert pod.main(runtime_check_argv(run)) == 1

    assert cause in capsys.readouterr().err
    assert record(state, pod.RUNTIME_RECORD)["stdout"] == output


def test_the_runtime_check_records_a_probe_that_exceeds_its_budget(pod_run, fp, capsys):
    run, state = pod_run

    def time_out(process):
        raise subprocess.TimeoutExpired(process.args, 300, output=b"partial")

    fp.register([sys.executable, "-c", fp.any()], callback=time_out)

    assert pod.main(runtime_check_argv(run)) == 1

    assert "exceeded 300 seconds" in capsys.readouterr().err
    assert record(state, pod.RUNTIME_RECORD)["stdout"] == "partial"


@pytest.mark.parametrize(
    ("layout", "cause"),
    [
        ("no-device", "holds 0 RDMA verbs devices"),
        ("two-devices", "holds 2 RDMA verbs devices"),
        ("other-hca", "allocated HCA mlx5_9"),
        ("empty-ibdev", "names no HCA"),
        ("no-ibdev", "is unreadable"),
    ],
)
def test_the_runtime_check_fails_without_the_planned_hca(pod_run, fp, capsys, layout, cause):
    run, state = pod_run
    devices = pod.local(pod.VERBS_DEVICES)
    ibdev = pod.local(pod.VERBS_CLASS) / "uverbs0" / "ibdev"
    if layout == "no-device":
        (devices / "uverbs0").unlink()
    elif layout == "two-devices":
        (devices / "uverbs1").touch()
    elif layout == "other-hca":
        ibdev.write_text("mlx5_9\n")
    elif layout == "empty-ibdev":
        ibdev.write_text("\n")
    else:
        ibdev.unlink()

    assert pod.main(runtime_check_argv(run)) == 1

    assert cause in capsys.readouterr().err
    assert cause in record(state, pod.RUNTIME_RECORD)["error"]
    assert not fp.calls


@pytest.fixture
def passed_pod(prepared_kubernetes, pod_steps):
    """Run both pod init steps and return the launch and state paths."""
    run = prepared_kubernetes()
    return run, pod_steps(run)


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        ("variables", "environment variable names"),
        ("arguments", "engine arguments differ"),
        ("no-records", "is unreadable"),
        ("other-pod", "another launch plan or pod"),
        ("failed-step", "records a failure"),
        ("tree", "tree digest"),
        ("no-verdict", "did not pass"),
        ("other-hca", "differs from the HCA"),
        ("output", "recorded runtime check output fails"),
        ("verdict", "recorded verdict differs"),
    ],
)
def test_the_serve_step_refuses_to_start_an_unchecked_engine(
    passed_pod, monkeypatch, capsys, change, cause
):
    run, state = passed_pod
    argv = serve_argv(run)
    runtime_path = state / pod.RUNTIME_RECORD
    runtime = record(state, pod.RUNTIME_RECORD)
    checkpoint = record(state, pod.CHECKPOINT_RECORD)
    if change == "variables":
        argv[1] = "lower-case"
    elif change == "arguments":
        argv.append("--enforce-eager")
    elif change == "no-records":
        runtime_path.unlink()
    elif change == "other-pod":
        monkeypatch.setenv(pod.POD_UID_ENV, "another")
    elif change == "failed-step":
        runtime_path.write_text(json.dumps({**runtime, "error": "probe"}))
    elif change == "tree":
        checkpoint["model_tree_sha256"] = "0" * 64
        (state / pod.CHECKPOINT_RECORD).write_text(json.dumps(checkpoint))
    elif change == "no-verdict":
        runtime_path.write_text(json.dumps({**runtime, "verdict": None}))
    elif change == "other-hca":
        runtime_path.write_text(json.dumps({**runtime, "transfer_device": {}}))
    elif change == "output":
        runtime_path.write_text(json.dumps({**runtime, "stdout": ""}))
    else:
        runtime_path.write_text(json.dumps({**runtime, "verdict": {"notes": []}}))

    assert pod.main(argv) == 1

    assert cause in capsys.readouterr().err
    assert list(pod.local(pod.ENGINE).iterdir()) == []


@pytest.mark.parametrize(
    "argv", [[], ["checkpoint", "user"], ["runtime-check", "300"], ["serve", "VLLM_API_KEY"]]
)
def test_main_prints_its_usage_for_unknown_arguments(capsys, argv):
    assert pod.main(argv) == 1

    assert "usage: pod.py" in capsys.readouterr().err


def test_the_tee_command_names_the_credential_variables_and_holds_no_value(tmp_path):
    command = pod.tee_command(tmp_path / "startup.log", ["VLLM_API_KEY"])

    assert command[:4] == [sys.executable, "-I", "-B", "-c"]
    assert command[5:] == [
        str(tmp_path / "startup.log"),
        str(pod.STARTUP_LOG_BYTES),
        pod.STARTUP_LOG_FULL.decode(),
        "VLLM_API_KEY",
    ]


def test_process_directory_replaces_the_directories_of_earlier_processes(pod_run):
    # Field 22 of /proc/self/stat is the start time in clock ticks.
    proc = pod.local(pod.PROC / "self")
    proc.mkdir(parents=True)
    ticks = " ".join(["S", *map(str, range(1, 19)), "4242"])
    (proc / "stat").write_text(f"77 (python3) {ticks}\n")
    engine = pod.local(pod.ENGINE)
    (engine / "12-1").mkdir()
    (engine / "stray").write_text("")

    directory = pod.process_directory()

    assert directory.name == "77-4242"
    assert [path.name for path in engine.iterdir()] == ["77-4242"]


def test_inspect_records_each_inspection_of_the_engine_container(pod_run, fp, tmp_path):
    run, _ = pod_run
    plan = json.loads((run / "launch.json").read_text())
    calls = []

    def inspection(process):
        calls.append(process.args)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(process.args, 300)

    fp.register([sys.executable, fp.any()], callback=inspection, stdout="seen", occurrences=20)
    device = {"ucx_net_devices": f"{HCA}:1"}

    pod.inspect(plan, "0" * 64, device, tmp_path)

    records = json.loads((tmp_path / pod.INSPECTIONS_RECORD).read_text())
    assert len(records) == len(calls) > 1
    assert sum("error" in row for row in records.values()) == 1
    assert all(row["argv"][0] != sys.executable for row in records.values())
