"""Tests for the start of serving containers and of engines that share a GPU."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment.launch_engine import start as start_module
from narwhal.deployment.launch_engine.plan import load
from narwhal.deployment.launch_engine.start import (
    distinct_roles_and_ports,
    exit_cause,
    gpu_memory,
    start,
    start_shared,
    validate_shared_runs,
)
from narwhal.files import digest

from .conftest import write_checked

CID = "c" * 64
GPU = "GPU-1"


@pytest.fixture
def checked_run(prepared):
    """Prepared launch directory with a passing runtime check."""
    run = prepared()
    write_checked(run)
    return run


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        ("unchecked", "checked.json"),
        ("hook", "cache capture hook changed"),
        ("launcher", "launcher changed"),
        ("hook-plan", "plan changed"),
        ("model", "model files changed"),
        ("container", "already has a container"),
    ],
)
def test_start_refuses_a_launch_directory_that_changed_or_started(checked_run, change, cause):
    run = checked_run
    files = {
        "unchecked": "checked.json",
        "hook": "hook/sitecustomize.py",
        "launcher": "hook/launch_engine.py",
        "hook-plan": "hook/launch.json",
    }
    if change in files:
        path = run / files[change]
        path.chmod(0o600)
        path.unlink() if change == "unchecked" else path.write_text("# changed\n")
    elif change == "model":
        (run.parent / "model/extra.bin").write_bytes(b"x")
    else:
        (run / "container.id").write_text(CID + "\n")

    with pytest.raises((ValueError, OSError), match=cause):
        start(run, load(run))


def test_start_creates_a_container_whose_configuration_holds_no_api_key(prepared, monkeypatch):
    run = prepared(env_settings={"NARWHAL_ENGINE_API_KEY": "engine-key"})
    write_checked(run)
    commands = []

    def docker(command, run, log):
        commands.append(command)
        return {"create": CID, "inspect": "2026-01-02T03:04:05Z"}.get(command[0], "")

    monkeypatch.setattr(start_module, "docker", docker)
    start(run, load(run))

    create = commands[0]
    options = create[: create.index("--entrypoint")]
    assert options[options.index("--env-file") + 1] == str(run / "container.env")
    assert f"type=bind,src={run / 'credentials'},dst=/narwhal-credentials,readonly" in options
    assert create[create.index("--entrypoint") + 1] == "/bin/sh"
    assert not any("engine-key" in part for command in commands for part in command)
    assert "engine-key" not in (run / "container.env").read_text()


@pytest.mark.parametrize(
    ("records", "cause"),
    [
        ({"cache-layout.json": "{}"}, "cache-layout.json holds evidence"),
        ({"container.id": "short\n"}, "does not hold a container ID"),
        ({"container-start.json": "{}"}, "names no container.id"),
    ],
    ids=["used", "invalid-id", "start-without-id"],
)
def test_replace_unrecorded_refuses_a_directory_whose_start_it_cannot_take_back(
    checked_run, records, cause
):
    for name, text in records.items():
        (checked_run / name).write_text(text)

    with pytest.raises(ValueError, match=cause):
        start(checked_run, load(checked_run), replace_unrecorded=True)


@pytest.mark.parametrize(
    ("logs", "cause"),
    [
        ("INFO ok\nValueError: bad dtype\nWARNING shutdown\n", "ValueError: bad dtype"),
        (
            "RuntimeError: CUDA out of memory\nRuntimeError: See root cause above\n",
            "RuntimeError: CUDA out of memory",
        ),
        ("INFO nothing failed\n", ""),
    ],
    ids=["last-exception", "wrapper", "none"],
)
def test_exit_cause_names_the_last_engine_exception(logs, cause):
    assert exit_cause(logs) == cause


def register_gpus(fp, rows, returncode=0):
    """Register the nvidia-smi memory rows returned by the fake subprocess."""
    fp.register(
        [fp.any(min=1, max=1), "--query-gpu=uuid,memory.used,memory.total", fp.any()],
        stdout="\n".join(rows),
        stderr="driver failed" if returncode else "",
        returncode=returncode,
    )


def test_gpu_memory_reads_the_used_and_total_memory_of_one_gpu(fp):
    register_gpus(fp, ["GPU-0, 10, 100", f"{GPU}, 2000, 80000"])

    assert gpu_memory(GPU) == {"used_mib": 2000, "total_mib": 80000}


@pytest.mark.parametrize(
    ("rows", "returncode", "cause"),
    [
        ([f"{GPU}, 10, 0"], 0, GPU),
        (["GPU-0, 10, 100"], 0, GPU),
        ([], 1, "driver failed"),
    ],
    ids=["zero-total", "absent", "failed"],
)
def test_gpu_memory_refuses_a_missing_or_unusable_gpu(fp, rows, returncode, cause):
    register_gpus(fp, rows, returncode)

    with pytest.raises(ValueError, match=cause):
        gpu_memory(GPU)


@pytest.fixture
def shared_runs(prepared):
    """Function that prepares launch directories sharing one GPU by memory fraction."""

    def prepare_shared(*fractions, allowance=0.9):
        runs = []
        for n, fraction in enumerate(fractions, start=1):
            shared = {
                "group": "g",
                "gpu_uuid": GPU,
                "device_allowance": allowance,
                "gpu_memory_utilization": fraction,
            }
            run = prepared(
                name=f"engine-{n}",
                record_settings={
                    "role": f"engine-{n}",
                    "shared_device": shared,
                    "environment.CUDA_VISIBLE_DEVICES": GPU,
                    "runtime.extra_args": ["--gpu-memory-utilization", str(fraction)],
                },
                env_settings={
                    f"NARWHAL_NODE_{n}_IP": "10.0.0.11",
                    f"NARWHAL_NODE_{n}_URL": f"http://10.0.0.11:{8000 + n}",
                    "NARWHAL_ENGINE_PORT": str(8000 + n),
                    "NARWHAL_ATTEST_PORT": str(8100 + n),
                    "NARWHAL_KV_SIDE_CHANNEL_PORT": str(5600 + n),
                },
            )
            write_checked(run)
            runs.append(run)
        return runs

    return prepare_shared


def test_validate_shared_runs_returns_each_plan_on_the_shared_gpu(shared_runs):
    runs = shared_runs(0.4, 0.4)

    selected = validate_shared_runs(runs)

    assert [plan["role"] for _, plan in selected] == ["engine-1", "engine-2"]


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        ("one-run", "two to eight"),
        ("over-budget", "above allowance"),
        ("started", "already has a startup record"),
        ("other-gpu", "identity or allowance differs"),
        ("native-backend", "launch backend differs"),
        ("unshared", "declared device allocation"),
    ],
)
def test_validate_shared_runs_refuses_plans_that_cannot_share_the_gpu(
    shared_runs, prepared, change, cause
):
    runs = shared_runs(0.5, 0.5) if change == "over-budget" else shared_runs(0.4, 0.4)
    backend = "container"
    if change == "one-run":
        runs = runs[:1]
    elif change == "started":
        (runs[1] / "container.id").write_text(CID)
    elif change == "other-gpu":
        plan = json.loads((runs[1] / "launch.json").read_text())
        plan["shared_device"]["gpu_uuid"] = "GPU-2"
        (runs[1] / "launch.json").write_text(json.dumps(plan))
        write_checked(runs[1])
    elif change == "native-backend":
        backend = "native"
    elif change == "unshared":
        runs[0] = prepared(name="plain")

    with pytest.raises(ValueError, match=cause):
        validate_shared_runs(runs, backend=backend)


def test_validate_shared_runs_refuses_a_device_that_names_another_gpu(shared_runs):
    runs = shared_runs(0.4, 0.4)
    env = runs[1] / "container.env"
    plan = json.loads((runs[1] / "launch.json").read_text())
    env.write_text(env.read_text().replace(f"CUDA_VISIBLE_DEVICES={GPU}", "CUDA_VISIBLE_DEVICES=X"))
    plan["env_sha256"] = digest(env)
    (runs[1] / "launch.json").write_text(json.dumps(plan))
    write_checked(runs[1])

    with pytest.raises(ValueError, match="CUDA_VISIBLE_DEVICES='X'"):
        validate_shared_runs(runs)


def test_distinct_roles_and_ports_refuses_a_repeated_port():
    plans = [
        {
            "role": f"engine-{n}",
            "endpoint": "http://h:8000",
            "attestation_port": 8000 + n,
            "side_channel_port": 9000 + n,
        }
        for n in (1, 2)
    ]

    with pytest.raises(ValueError, match="engine-2 engine port 8000 collides with engine-1"):
        distinct_roles_and_ports([(None, plan) for plan in plans])


def test_distinct_roles_and_ports_refuses_an_nccl_port_two_plans_share():
    plans = [
        {
            "role": f"engine-{n}",
            "engine": "sglang",
            "endpoint": f"http://h:{8000 + n}",
            "attestation_port": 9000 + n,
            "side_channel_port": 5600 + n,
            "nccl_port": 29000,
        }
        for n in (1, 2)
    ]

    with pytest.raises(ValueError, match="engine-2 NCCL port 29000 collides with engine-1 NCCL"):
        distinct_roles_and_ports([(None, plan) for plan in plans])


def test_distinct_roles_and_ports_refuses_a_repeated_role():
    plan = {"role": "engine-1", "endpoint": "http://h:1", "attestation_port": 2}
    plan["side_channel_port"] = 3

    with pytest.raises(ValueError, match="duplicate engine role"):
        distinct_roles_and_ports([(None, plan), (None, dict(plan))])


def test_start_shared_records_a_failure_when_free_memory_is_below_the_budget(shared_runs, fp):
    runs = shared_runs(0.4, 0.4)
    register_gpus(fp, [f"{GPU}, 70000, 80000"])
    register_gpus(fp, [f"{GPU}, 70000, 80000"])

    with pytest.raises(ValueError, match="free GPU memory is below"):
        start_shared(runs, 5)

    record = json.loads((runs[0] / "shared-start.json").read_text())
    assert (record["status"], record["role"]) == ("failed", "engine-1")
    assert record["gpu_before"] == {"used_mib": 70000, "total_mib": 80000}
    assert record["budget_mib"] == 32000.0
    assert not (runs[0] / "container.id").exists()
    assert not (runs[1] / "shared-start.json").exists()
