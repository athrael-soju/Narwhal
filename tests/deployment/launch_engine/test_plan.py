"""Tests for launch plan preparation, model pins, the environment digest and cache events."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path

import pytest

from narwhal.deployment import credential_files
from narwhal.deployment.launch_engine import plan as plan_module
from narwhal.deployment.launch_engine.plan import (
    build,
    check_model_files,
    config_files_changed,
    credentials,
    launch_headers,
    load,
    model_file_changed,
    option,
    read_env,
    serving_command,
)
from narwhal.deployment.spec.topology import default_ports
from narwhal.files import digest


def test_prepare_writes_a_private_launch_directory_with_the_plan_and_its_hook(prepared, capsys):
    run = prepared()

    plan = json.loads((run / "launch.json").read_text())
    assert (run / "hook/launch.json").read_text() == (run / "launch.json").read_text()
    assert stat.S_IMODE((run / "launch.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((run / "hook").stat().st_mode) == 0o755
    assert stat.S_IMODE((run / "hook/launch_engine.py").stat().st_mode) == 0o644
    assert digest(run / "hook/sitecustomize.py") == plan["cache_capture_sha256"]
    assert (plan["role"], plan["engine"], plan["endpoint"]) == (
        "engine-1",
        "vllm",
        "http://10.0.0.11:8000",
    )
    assert plan["args"][plan["args"].index("--model") + 1] == "/model"
    assert "Prepared engine-1" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("backend", "env_file", "hook_path"),
    [("container", "container.env", "/narwhal-hooks"), ("native", "engine.env", None)],
)
def test_prepare_writes_the_engine_environment_with_transfer_and_side_channel_values(
    prepared, backend, env_file, hook_path
):
    run = prepared(backend=backend, env_settings={"NARWHAL_ENGINE_API_KEY": "engine-key"})

    values = read_env(run / env_file)
    assert values["UCX_TLS"] == "tcp,sm,self,cuda"
    assert values["UCX_TCP_PORT_RANGE"] == "20000-20010"
    assert values["NIXL_HOST_IP"] == values["VLLM_NIXL_SIDE_CHANNEL_HOST"] == "10.0.0.11"
    assert values["VLLM_NIXL_SIDE_CHANNEL_PORT"] == "5600"
    assert values["PYTHONPATH"] == (hook_path or str(run / "hook"))
    assert "UCX_SHM_DEVICES" not in values


def test_a_container_plan_keeps_the_api_key_in_a_private_file_outside_its_environment(prepared):
    run = prepared(env_settings={"NARWHAL_ENGINE_API_KEY": "engine-key"})

    assert "engine-key" not in (run / "container.env").read_text()
    assert "engine-key" not in (run / "launch.json").read_text()
    assert (run / "credentials/VLLM_API_KEY").read_text() == "engine-key"
    assert stat.S_IMODE((run / "credentials").stat().st_mode) == 0o700
    assert stat.S_IMODE((run / "credentials/VLLM_API_KEY").stat().st_mode) == 0o600


def test_a_native_plan_keeps_the_api_key_in_its_process_environment(prepared):
    run = prepared(backend="native", env_settings={"NARWHAL_ENGINE_API_KEY": "engine-key"})

    assert read_env(run / "engine.env")["VLLM_API_KEY"] == "engine-key"
    assert not (run / "credentials").exists()


def test_the_serving_container_mounts_the_key_file_and_loads_it_before_the_engine(prepared):
    run = prepared(env_settings={"NARWHAL_ENGINE_API_KEY": "engine-key"})
    plan = load(run)

    options, command = serving_command(run, plan)

    assert options == [
        "--mount",
        f"type=bind,src={run / 'credentials'},dst=/narwhal-credentials,readonly",
    ]
    assert command == [*credential_files.prefix(["VLLM_API_KEY"]), "python3", *plan["args"]]
    assert all("engine-key" not in part for part in [*options, *command, *plan["common"]])


def test_the_serving_command_requires_the_configured_api_key_file(prepared):
    run = prepared(env_settings={"NARWHAL_ENGINE_API_KEY": "engine-key"})
    (run / "credentials/VLLM_API_KEY").unlink()

    with pytest.raises(ValueError, match="VLLM_API_KEY is missing; prepare a fresh launch plan"):
        serving_command(run, load(run))


def test_the_serving_command_accepts_an_engine_without_an_api_key(prepared):
    run = prepared()
    plan = load(run)

    assert serving_command(run, plan)[1] == [*credential_files.prefix(), "python3", *plan["args"]]


def test_the_serving_command_needs_the_credential_directory_of_a_fresh_plan(prepared):
    run = prepared()
    (run / "credentials").rmdir()

    with pytest.raises(ValueError, match="prepare a fresh launch plan"):
        serving_command(run, load(run))


def test_a_native_plan_binds_the_engine_address_and_records_its_interpreter(prepared):
    run = prepared(backend="native")

    plan = load(run)
    assert plan["backend"] == "native"
    assert plan["args"][plan["args"].index("--host") + 1] == "10.0.0.11"
    assert plan["model_revision"] == "f" * 40
    assert plan["attestation_url"] == "http://10.0.0.11:8010/v1/attestation"
    assert os.path.isabs(plan["python_executable"])
    assert plan["common"] == []


def test_ucx_rdma_shares_no_host_memory_and_copies_gpu_memory(prepared, kubernetes_record):
    run = prepared(base=kubernetes_record)

    values = read_env(run / "container.env")
    assert values["UCX_TLS"] == "rc,sm,self,cuda_copy"
    assert values["UCX_SHM_DEVICES"] == "none"
    assert "/dev/infiniband/uverbs0" in load(run)["common"]


def test_an_engine_that_sees_peer_gpus_joins_the_host_pid_namespace_and_evicts_peers(prepared):
    run = prepared(
        record_settings={
            "environment.CUDA_VISIBLE_DEVICES": "0,1",
            "runtime.environment": {"UCX_CUDA_IPC_CACHE": "n"},
        }
    )

    plan = load(run)
    assert plan["cuda_ipc_peers"] is True
    assert plan["common"][-2:] == ["--pid", "host"]
    assert plan["connector"]["kv_connector_extra_config"]["engine_ttl"] == 60


def test_a_rocm_engine_runs_without_a_seccomp_filter(prepared):
    run = prepared(
        record_settings={
            "gpu_visibility_env": "ROCR_VISIBLE_DEVICES",
            "environment": {"ROCR_VISIBLE_DEVICES": "0"},
        }
    )

    plan = load(run)
    assert plan["ucx_tls"] == "tcp,sm,self,rocm"
    assert plan["common"][-2:] == ["--security-opt", "seccomp=unconfined"]


def test_a_shared_device_plan_records_its_allocation(prepared):
    shared = {"group": "g", "gpu_uuid": "GPU-1", "device_allowance": 0.9}
    run = prepared(record_settings={"shared_device": {**shared, "gpu_memory_utilization": 0.4}})

    assert load(run)["shared_device"]["gpu_uuid"] == "GPU-1"


@pytest.mark.parametrize(
    ("record_settings", "env_settings", "cause"),
    [
        ({}, {"NARWHAL_ENGINE_IMAGE": "vllm:latest"}, "NARWHAL_ENGINE_IMAGE"),
        ({"role": "prefill"}, {}, "engine role"),
        ({}, {"NARWHAL_ATTEST_PORT": "8000"}, "ports"),
        ({}, {"NARWHAL_KV_SIDE_CHANNEL_PORT": "70000"}, "ports"),
        ({}, {"NARWHAL_NODE_1_URL": "https://10.0.0.11:8000"}, "engine URL"),
        ({}, {"NARWHAL_NODE_1_URL": "http://10.0.0.11:9000"}, "engine URL"),
        ({"transfer.gpu_tls": "rocm"}, {}, "transfer.gpu_tls"),
        ({"environment.UCX_LOG_LEVEL": "a\nb"}, {}, "one line"),
        ({"runtime.expected_packages": {"vllm": "1"}}, {}, "expected_packages"),
        ({"runtime.expected_packages.nixl": "<1.0"}, {}, "expected_packages"),
        ({"runtime.model_dtype": "float32"}, {}, "runtime.model_dtype"),
        ({"runtime.block_size": 0}, {}, "block_size"),
        ({"runtime.kv_lease_s": 5}, {}, "kv_lease_s"),
        ({"runtime.gguf_plugin_python_sha256": "0" * 64}, {}, "gguf_plugin"),
        ({"runtime.extra_args": ["--block-size", "8"]}, {}, "runtime.block_size"),
        ({"runtime.extra_args": ["--port", "1"]}, {}, "--port"),
        ({"runtime.extra_args": ["--gpu-memory-utilization"]}, {}, "--gpu-memory-utilization"),
        ({"runtime.environment": {"CUDA_VISIBLE_DEVICES": "1"}}, {}, "CUDA_VISIBLE_DEVICES"),
        ({"runtime.environment": {"VLLM_SECRET": "x"}}, {}, "VLLM_SECRET"),
        ({"runtime.environment": {"HOME": "/root"}}, {}, "HOME"),
        ({"runtime.prefix_caching": False, "runtime.kv_events": True}, {}, "prefix caching"),
        ({"runtime.prefix_caching": "yes"}, {}, "runtime.prefix_caching"),
        ({"runtime.tokenizer": "--tokenizer"}, {}, "runtime.tokenizer"),
        ({"runtime.max_sequences": 0}, {}, "runtime.max_sequences"),
        ({"shared_device": {"gpu_memory_utilization": 0.4}, "gpu_ids": ["0", "1"]}, {}, "TP=1"),
        ({"shared_device": {"gpu_memory_utilization": 0.5}}, {}, "shared GPU budget"),
        (
            {"shared_device": {"gpu_memory_utilization": 0.4}, "runtime.extra_args": []},
            {},
            "memory-utilization",
        ),
        ({}, {"NARWHAL_MODEL_CONFIG_SHA256": "0" * 64}, "NARWHAL_MODEL_CONFIG_SHA256"),
        ({}, {"NARWHAL_MODEL_TREE_SHA256": "0" * 64}, "NARWHAL_MODEL_TREE_SHA256"),
        ({}, {"NARWHAL_CACHE_CAPTURE_HOOK_SHA256": "0" * 64}, "cache capture hook"),
    ],
    ids=[
        "image-tag",
        "role",
        "shared-port",
        "port-range",
        "url-scheme",
        "url-port",
        "gpu-tls",
        "multi-line-env",
        "no-nixl",
        "unresolved-version",
        "dtype",
        "block-size",
        "kv-lease",
        "one-gguf-pin",
        "extra-arg-sets-setting",
        "unknown-extra-arg",
        "extra-arg-without-value",
        "managed-env",
        "secret-env",
        "unprefixed-env",
        "events-without-cache",
        "switch-type",
        "tokenizer-flag",
        "count-bound",
        "shared-multi-gpu",
        "shared-budget",
        "shared-no-memory-arg",
        "config-pin",
        "tree-pin",
        "hook-pin",
    ],
)
def test_prepare_refuses_an_invalid_launch_input(
    prepared, tmp_path, record_settings, env_settings, cause
):
    with pytest.raises(ValueError, match=cause):
        prepared(record_settings=record_settings, env_settings=env_settings)

    assert not (tmp_path / "run").exists()


def test_eight_sglang_engines_on_one_host_take_distinct_nccl_ports(prepared, sglang_record):
    planned = []
    for n in range(1, 9):
        ports = default_ports(n)
        address = "10.0.0.11"
        run = prepared(
            base=sglang_record,
            name=f"engine-{n}",
            record_settings={"role": f"engine-{n}"},
            env_settings={
                **{f"NARWHAL_{name}": value for name, value in ports.items()},
                f"NARWHAL_NODE_{n}_IP": address,
                f"NARWHAL_NODE_{n}_URL": f"http://{address}:{ports['ENGINE_PORT']}",
            },
        )
        bootstrap = read_env(run / "container.env")["NARWHAL_SGLANG_BOOTSTRAP_PORT"]
        planned.append((load(run), int(bootstrap)))

    nccl = [int(option(plan["args"], "--nccl-port") or 0) for plan, _ in planned]
    http = {int(option(plan["args"], "--port") or 0) for plan, _ in planned}
    bootstrap = {port for _, port in planned}
    attestation = {plan["attestation_port"] for plan, _ in planned}
    assert nccl == [5701, 5702, 5703, 5704, 5705, 5706, 5707, 5708]
    assert [plan["nccl_port"] for plan, _ in planned] == nccl
    assert http == set(range(8001, 8009))
    assert bootstrap == set(range(5601, 5609))
    assert not set(nccl) & (http | bootstrap | attestation)


def test_an_nccl_port_in_the_engine_arguments_wins_over_the_planned_one(prepared, sglang_record):
    run = prepared(
        base=sglang_record, record_settings={"runtime.extra_args": ["--nccl-port", "29000"]}
    )

    plan = load(run)
    assert plan["args"].count("--nccl-port") == 1
    assert option(plan["args"], "--nccl-port") == "29000"
    assert plan["nccl_port"] == 29000


@pytest.mark.parametrize(
    ("record_settings", "env_settings", "cause"),
    [
        ({"runtime.extra_args": ["--nccl-port", "8000"]}, {}, "and NCCL ports must be distinct"),
        ({}, {"NARWHAL_NCCL_PORT": "5600"}, "and NCCL ports must be distinct"),
        ({"runtime.extra_args": ["--nccl-port", "port"]}, {}, "not a TCP port"),
        ({"runtime.extra_args": ["--nccl-port", "70000"]}, {}, "not a TCP port"),
        ({}, {"NARWHAL_NCCL_PORT": None}, "set NARWHAL_NCCL_PORT"),
    ],
    ids=["engine-port", "bootstrap-port", "not-a-number", "out-of-range", "unset"],
)
def test_prepare_refuses_an_sglang_nccl_port_it_cannot_use(
    prepared, sglang_record, tmp_path, record_settings, env_settings, cause
):
    with pytest.raises(ValueError, match=cause):
        prepared(base=sglang_record, record_settings=record_settings, env_settings=env_settings)

    assert not (tmp_path / "run").exists()


def test_a_vllm_plan_sets_no_nccl_port(prepared):
    plan = load(prepared())

    assert "--nccl-port" not in plan["args"]
    assert "nccl_port" not in plan


def test_build_refuses_an_unknown_backend(record, launch_env, tmp_path):
    with pytest.raises(ValueError, match="docker"):
        build(record, launch_env, tmp_path / "run", backend="docker")


def test_prepare_refuses_a_model_directory_with_a_comma(prepared, model_dir, launch_env):
    renamed = model_dir.rename(model_dir.with_name("model,a"))

    with pytest.raises(ValueError, match="comma-free"):
        prepared(env_settings={"NARWHAL_MODEL_DIR": str(renamed)})


def test_a_native_plan_requires_a_model_revision(prepared):
    with pytest.raises(ValueError, match="NARWHAL_MODEL_REVISION"):
        prepared(backend="native", env_settings={"NARWHAL_MODEL_REVISION": "main"})


def test_prepare_refuses_an_existing_launch_directory(prepared, tmp_path):
    (tmp_path / "run").mkdir()

    with pytest.raises(FileExistsError):
        prepared()


@pytest.fixture
def gguf(model_dir):
    """GGUF model file in the model directory and its SHA-256."""
    path = model_dir / "model.gguf"
    path.write_bytes(b"GGUF")
    return path, hashlib.sha256(b"GGUF").hexdigest()


GGUF_PACKAGES = {"vllm": "0.11.0", "nixl": "0.6.0", "vllm-gguf-plugin": "0.1.0"}


def test_a_container_plan_serves_a_pinned_gguf_file_from_the_model_mount(prepared, gguf):
    path, sha = gguf

    run = prepared(
        record_settings={"runtime.expected_packages": GGUF_PACKAGES},
        env_settings={"NARWHAL_MODEL_PATH": str(path), "NARWHAL_MODEL_SHA256": sha},
    )

    plan = load(run)
    assert plan["args"][plan["args"].index("--model") + 1] == "/model/model.gguf"
    assert (plan["model_path"], plan["model_sha256"]) == (str(path), sha)
    assert model_file_changed(plan) is False


@pytest.mark.parametrize(
    ("packages", "model_path", "pin", "cause"),
    [
        (GGUF_PACKAGES, "model.gguf", None, "NARWHAL_MODEL_SHA256"),
        (GGUF_PACKAGES, "model.gguf", "0" * 64, "NARWHAL_MODEL_SHA256"),
        (GGUF_PACKAGES, "link.gguf", "sha", "symbolic link"),
        (GGUF_PACKAGES, "../outside.gguf", "sha", "NARWHAL_MODEL_DIR"),
        (GGUF_PACKAGES, "missing.gguf", "sha", "NARWHAL_MODEL_DIR"),
        (None, "model.gguf", "sha", "vllm-gguf-plugin"),
        (GGUF_PACKAGES, "weights.safetensors", "sha", "model directory or a .gguf"),
    ],
    ids=["no-pin", "wrong-pin", "symlink", "outside", "missing", "no-plugin", "not-gguf"],
)
def test_prepare_refuses_an_unusable_model_file(
    prepared, gguf, model_dir, packages, model_path, pin, cause
):
    _, sha = gguf
    (model_dir / "link.gguf").symlink_to("model.gguf")
    (model_dir.parent / "outside.gguf").write_bytes(b"GGUF")
    settings = {"runtime.expected_packages": packages} if packages else {}

    with pytest.raises(ValueError, match=cause):
        prepared(
            record_settings=settings,
            env_settings={
                "NARWHAL_MODEL_PATH": str(model_dir / model_path),
                "NARWHAL_MODEL_SHA256": sha if pin == "sha" else pin,
            },
        )


def test_a_native_plan_covers_a_checkpoint_outside_the_model_directory(
    prepared, model_dir, tmp_path
):
    outside = tmp_path / "snapshot"
    outside.mkdir()
    (outside / "config.json").write_text("{}")

    run = prepared(backend="native", env_settings={"NARWHAL_MODEL_PATH": str(outside)})

    plan = load(run)
    assert plan["model_path"] == str(outside)
    check_model_files(plan)
    (outside / "extra.bin").write_bytes(b"x")
    with pytest.raises(ValueError, match="changed after launch preparation"):
        check_model_files(plan)


def test_a_native_plan_refuses_a_model_pin_for_a_model_directory(prepared, model_dir):
    with pytest.raises(ValueError, match="NARWHAL_MODEL_PATH"):
        prepared(
            backend="native",
            env_settings={
                "NARWHAL_MODEL_PATH": str(model_dir),
                "NARWHAL_MODEL_SHA256": "0" * 64,
            },
        )


def test_load_refuses_a_changed_engine_environment(prepared):
    run = prepared()
    with (run / "container.env").open("a") as stream:
        stream.write("VLLM_EXTRA=1\n")

    with pytest.raises(ValueError, match="engine environment changed"):
        load(run)


def test_load_refuses_a_launch_directory_without_its_salt(prepared):
    run = prepared()
    (run / "env.salt").unlink()

    with pytest.raises(ValueError, match=r"env\.salt"):
        load(run)


@pytest.mark.parametrize(
    ("mode", "size"), [(0o644, 32), (0o600, 31)], ids=["group-readable", "short"]
)
def test_load_refuses_a_salt_of_the_wrong_mode_or_size(prepared, mode, size):
    run = prepared()
    salt = run / "env.salt"
    salt.chmod(0o600)
    salt.write_bytes(b"s" * size)
    salt.chmod(mode)

    with pytest.raises(ValueError, match=r"env\.salt"):
        load(run)


def test_load_accepts_a_plan_that_records_the_plain_sha256_of_its_environment(prepared):
    run = prepared()
    plan = json.loads((run / "launch.json").read_text())
    plan["env_sha256"] = digest(run / "container.env")
    (run / "launch.json").write_text(json.dumps(plan))

    assert load(run) == plan


@pytest.mark.parametrize("document", ["[]", '{"role": "engine-1"}'], ids=["array", "no-digest"])
def test_load_refuses_a_plan_that_is_no_object_or_records_no_environment(prepared, document):
    run = prepared()
    (run / "launch.json").write_text(document)

    with pytest.raises(ValueError, match=r"launch\.json|engine environment"):
        load(run)


@pytest.mark.parametrize(
    "change",
    ["add", "rewrite", "remove-config"],
)
def test_check_model_files_refuses_a_model_directory_changed_after_prepare(
    prepared, model_dir, change
):
    plan = load(prepared())
    check_model_files(plan)
    if change == "add":
        (model_dir / "extra.bin").write_bytes(b"x")
    elif change == "rewrite":
        (model_dir / "weights.safetensors").write_bytes(b"other weights")
    else:
        (model_dir / "config.json").unlink()

    with pytest.raises(ValueError, match="prepare a fresh launch plan"):
        check_model_files(plan)


def test_check_model_files_refuses_a_plan_without_model_digests(prepared):
    plan = load(prepared())
    del plan["model_status_sha256"]

    with pytest.raises(ValueError, match="no model file digests"):
        check_model_files(plan)


def test_model_file_changed_reports_a_gguf_file_replaced_by_a_link(prepared, gguf):
    path, sha = gguf
    plan = load(
        prepared(
            record_settings={"runtime.expected_packages": GGUF_PACKAGES},
            env_settings={"NARWHAL_MODEL_PATH": str(path), "NARWHAL_MODEL_SHA256": sha},
        )
    )
    path.rename(path.with_name("moved.gguf"))
    path.symlink_to("moved.gguf")

    assert model_file_changed(plan) is True


def test_config_files_changed_names_nothing_for_a_plan_without_engine_files(prepared):
    run = prepared()

    assert config_files_changed(run, load(run)) is None


@pytest.fixture
def kv_root(monkeypatch):
    """Cache-event socket root in a new directory under the launch's socket root."""
    # A socket path holds at most 107 bytes, so the root must not follow a longer TMPDIR.
    with tempfile.TemporaryDirectory(dir=plan_module.KV_EVENTS_ROOT, prefix="kv") as directory:
        root = Path(directory)
        monkeypatch.setattr(plan_module, "KV_EVENTS_ROOT", root)
        yield root


def test_cache_events_bind_sockets_in_a_private_directory_mounted_into_the_container(
    prepared, kv_root
):
    run = prepared(record_settings={"runtime.kv_events": None})

    plan = load(run)
    socket_dir = plan["kv_events"]["socket_dir"]
    assert plan["kv_events"]["endpoint"] == "ipc:///narwhal-kv-events/events.sock"
    assert plan["kv_events"]["replay_endpoint"] == "ipc:///narwhal-kv-events/replay.sock"
    assert stat.S_IMODE(os.stat(socket_dir).st_mode) == 0o700
    assert f"type=bind,src={socket_dir},dst=/narwhal-kv-events" in plan["common"]
    assert "--kv-events-config" in plan["args"]


def test_cache_events_refuse_a_socket_directory_open_to_other_users(prepared, kv_root):
    shared = kv_root / f"narwhal-{os.geteuid()}"
    shared.mkdir()
    shared.chmod(0o755)

    with pytest.raises(ValueError, match="private to the launching user"):
        prepared(record_settings={"runtime.kv_events": None})


def test_cache_events_refuse_a_socket_path_beyond_the_socket_limit(prepared, kv_root, monkeypatch):
    deep = kv_root / ("d" * 80)
    deep.mkdir()
    monkeypatch.setattr(plan_module, "KV_EVENTS_ROOT", deep)

    with pytest.raises(ValueError, match="107 bytes"):
        prepared(record_settings={"runtime.kv_events": None})


@pytest.mark.parametrize("backend", ["container", "native"])
def test_launch_headers_carry_the_engine_key_of_the_launch(prepared, backend):
    run = prepared(backend=backend, env_settings={"NARWHAL_ENGINE_API_KEY": "engine-key"})

    assert launch_headers(run, load(run)) == {"Authorization": "Bearer engine-key"}


def test_launch_headers_of_a_container_without_a_key_file_are_none(prepared):
    run = prepared()

    assert launch_headers(run, load(run)) is None


def test_credentials_hold_the_engine_key_and_the_router_token(prepared, monkeypatch):
    run = prepared(env_settings={"NARWHAL_ENGINE_API_KEY": "engine-key"})
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", "router-token")
    monkeypatch.delenv("NARWHAL_ENGINE_KEY", raising=False)

    assert credentials(run, load(run)) == {"engine-key", "router-token"}


def test_credentials_of_a_launch_without_an_environment_file_hold_the_process_values(
    prepared, monkeypatch
):
    run = prepared()
    plan = load(run)
    (run / "container.env").unlink()
    monkeypatch.setenv("NARWHAL_ENGINE_KEY", "process-key")
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN", raising=False)

    assert credentials(run, plan) == {"process-key"}
