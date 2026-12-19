"""Tests for the narwhal deploy commands on SSH hosts."""

from __future__ import annotations

import json
import re
import subprocess
from functools import partial

import pytest

from narwhal import command
from narwhal.backends import load
from narwhal.deployment import cli as deploy_cli
from narwhal.deployment.capacity.estimate import UNDERIVED
from narwhal.deployment.capacity.feasibility import declares_eight_bit_kv
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.pipeline.commands import RemoteError
from narwhal.deployment.pipeline.deploy_graph import DEPLOY_GRAPH
from narwhal.deployment.pipeline.graph import INPUT
from narwhal.deployment.spec import topology
from narwhal.deployment.spec.hosts import Host
from narwhal.deployment.ssh import commands as ssh_commands
from tests.backends.test_discovery import CONNECTORS, PACKAGES
from tests.deployment.capacity.test_feasibility import CONFIG as PRICED
from tests.deployment.capacity.test_feasibility import HYBRID_27B

A, B, C = "deploy@host-a", "deploy@host-b", "deploy@host-c"
RELEASE = ("--release-manifest", "manifest.json", "--skip-signature-check")
CONFIG = json.dumps({"architectures": ["TestForCausalLM"]})
PLATFORM = "narwhal-platform linux/amd64\n"
# The script that reads the images a host holds, and not the one that pulls them.
HELD = "(?s)(?!.*docker pull).*narwhal-platform.*"
# The script that reads the GPUs of a host that holds no host image.
GPU_READ = "(?s).*nvidia-smi --query-gpu=.*"
# More reads of the host image than one test makes.
READS = 100


@pytest.fixture
def checked(fp, answer, round_trip):
    """Function that registers the host check answers of both hosts."""

    def register(a=None, b=None, config=CONFIG, image=PLATFORM, gpus=""):
        # Host A's read of the host image fails when A holds no image, which cancels the read
        # on host B. Whether B's read ran by then depends on thread timing, so its answer must
        # not be the next one in the order of host B.
        fp.register(["ssh", fp.any(), B, fp.regex(HELD)], stdout=PLATFORM, occurrences=READS)
        fp.register(["ssh", fp.any(), fp.regex(GPU_READ)], stdout=gpus, occurrences=READS)
        answer(round_trip(a), destination=A)
        answer(round_trip(b), destination=B)
        if config is not None:
            answer(config, destination=A)
        answer(image, destination=A, returncode=0 if image else 1)

    return register


@pytest.fixture
def accessed(fleet_file, deploy, checked, answer):
    """Result of a run that reached the access stage."""
    checked()
    answer("host-a\n", destination=A)
    answer("host-b\n", destination=B)
    status, result = deploy("run", "--fleet", str(fleet_file), "--until", "access", *RELEASE)
    assert status == 0, result["errors"]
    return result


@pytest.fixture
def inventory(tmp_path):
    """Hosts file of two engine hosts with the router on node-1."""
    path = tmp_path / "hosts.local.json"
    hosts = [
        {"id": "node-1", "ssh_env": "NARWHAL_NODE_1_SSH", "roles": ["engine-1", "router"]},
        {"id": "node-2", "ssh_env": "NARWHAL_NODE_2_SSH", "roles": ["engine-2"]},
    ]
    path.write_text(json.dumps({"hosts": hosts}))
    return path


def messages(result):
    """Error messages of a command result."""
    return [error["message"] for error in result["errors"]]


def test_plan_lists_each_stage_run_would_run(fleet_file, deploy, checked):
    checked()

    status, result = deploy("plan", "--fleet", str(fleet_file), *RELEASE)

    assert (status, result["status"]) == (0, "success")
    assert result["data"]["stages"][0] == {
        "stage": "access[node-1]",
        "runs": True,
        "reasons": ["no attempt yet"],
    }
    assert result["data"]["hosts"] == {}
    assert any("no router failover" in note for note in result["data"]["notes"])


@pytest.mark.parametrize(
    ("b", "named"),
    [
        (
            {"listeners": 'LISTEN 0 1 0.0.0.0:8002 0.0.0.0:* users:(("nginx",pid=7,fd=3))\n'},
            "node-2: port 8002, where engine-2's HTTP server will listen",
        ),
        ({"info.status": "1\n", "info.err": "denied\n"}, "node-2: the user cannot reach"),
    ],
    ids=["held-port", "docker"],
)
def test_plan_fails_the_gate_naming_each_host_problem(fleet_file, deploy, checked, b, named):
    checked(b=b)

    status, result = deploy("plan", "--fleet", str(fleet_file), *RELEASE)

    assert (status, result["status"]) == (1, "failed_gate")
    assert [message for message in messages(result) if message.startswith(named)]
    assert list(result["data"]["hosts"]) == ["node-2"]


def test_plan_names_an_engine_host_it_cannot_inspect_in_the_host_image(fleet_file, deploy, checked):
    checked(image="")

    status, result = deploy("plan", "--fleet", str(fleet_file), *RELEASE)

    assert status == 1
    assert messages(result)[0].startswith("node-1: plan could not inspect this host")


PAIR = """    standby:
      host: node-3
      url: "http://192.0.2.12:8000"
    loadBalancer:
      url: "http://192.0.2.10:8080"
"""


def test_plan_refuses_a_router_host_clock_far_from_the_witness_host(
    fleet_file, deploy, checked, answer, round_trip
):
    text = fleet_file.read_text().replace(
        "    router:\n", "      - name: node-3\n        destination: deploy@host-c\n    router:\n"
    )
    fleet_file.write_text(text.replace("    runDir:", PAIR + "    runDir:"))
    answer(round_trip({"addresses": "inet 192.0.2.12/24\n", "clock": "1060.5\n"}), destination=C)
    checked()

    status, result = deploy("plan", "--fleet", str(fleet_file), *RELEASE)

    assert status == 1
    assert len(messages(result)) == 1
    assert messages(result)[0].startswith("node-3: this host's clock runs at least")


def test_plan_refuses_a_ucx_tcp_range_among_the_hosts_ephemeral_ports(fleet_file, deploy, checked):
    launch = "\n    launch:\n      - name: NARWHAL_TRANSFER_TRANSPORT\n        value: ucx_tcp\n"
    text = fleet_file.read_text()
    fleet_file.write_text(text.replace("\n  slo:", launch + "  slo:", 1))
    checked(b={"ephemeral": "20150 30000\n"})

    status, result = deploy("plan", "--fleet", str(fleet_file), *RELEASE)

    assert status == 1
    assert len(messages(result)) == 1
    assert (
        "node-2: engine-2's UCX TCP port range 20100-20199 shares 20150-20199"
        in messages(result)[0]
    )


def test_plan_fails_the_gate_of_a_host_it_cannot_reach(fleet_file, deploy, answer, round_trip):
    answer(round_trip(), destination=A)
    answer(stderr="deploy@host-b: Permission denied (publickey).\n", returncode=255, destination=B)

    status, result = deploy("plan", "--fleet", str(fleet_file), *RELEASE)

    assert status == 1
    assert len(messages(result)) == 1
    assert messages(result)[0].startswith("node-2: blocked at check Docker")


def test_plan_refuses_a_model_dtype_the_engines_do_not_load(fleet_file, deploy, checked):
    checked(config=json.dumps({"torch_dtype": "float32"}))

    status, result = deploy("plan", "--fleet", str(fleet_file), *RELEASE)

    assert (status, result["status"]) == (1, "failed_gate")
    assert any("dtype float32" in message for message in messages(result))


def launched(fleet_file, *entries):
    """Add each name and value pair to the fleet file as a spec.engines.launch entry."""
    items = "".join(f"      - name: {name}\n        value: {value}\n" for name, value in entries)
    text = fleet_file.read_text()
    fleet_file.write_text(text.replace("\n  slo:", f"\n    launch:\n{items}  slo:", 1))


@pytest.mark.parametrize(
    ("entries", "refusal"),
    [
        (
            [("NARWHAL_KV_CACHE_DTYPE", "fp8_e4m3"), ("NARWHAL_ENGINE_BACKEND", "trtllm")],
            "discover would refuse the KV cache dtype 'fp8_e4m3', which TensorRT-LLM engines do "
            "not launch: set the spec.engines.launch entry NARWHAL_KV_CACHE_DTYPE to one of "
            "auto, fp8",
        ),
        (
            [("NARWHAL_NODE_2_KV_CACHE_DTYPE", "fp8")],
            "discover would refuse the fleet: set the spec.engines.launch entry "
            "NARWHAL_KV_CACHE_DTYPE once for the fleet, not the spec.engines.launch entry "
            "NARWHAL_NODE_2_KV_CACHE_DTYPE",
        ),
        (
            [("NARWHAL_ENGINE_BACKEND", "llamacpp")],
            "discover would refuse the fleet: backend 'llamacpp' has no engine launcher",
        ),
    ],
    ids=["backend-type", "per-engine", "no-launcher"],
)
def test_plan_refuses_launch_entries_discover_refuses(
    fleet_file, deploy, checked, entries, refusal
):
    launched(fleet_file, *entries)
    checked()

    status, result = deploy("plan", "--fleet", str(fleet_file), *RELEASE)

    assert (status, result["status"]) == (1, "failed_gate")
    assert refusal in messages(result)


QUANTIZED = json.dumps({"quantization": {"quant_algo": "FP8", "kv_cache_quant_algo": "FP8"}})
TARGETS = '  slo:\n    ttftS: "30"\n    tpotS: "1"\n'


def test_plan_reads_quantization_file_beside_host_config(fleet_file, deploy, checked, fp):
    fleet_file.write_text(fleet_file.read_text().replace("  slo:\n", TARGETS, 1))
    checked(config=f"{json.dumps(PRICED)}\0{QUANTIZED}\n")

    status, result = deploy("plan", "--fleet", str(fleet_file), *RELEASE)

    assert status == 0
    assert any("/srv/models/served-model/hf_quant_config.json" in call[-1] for call in fp.calls)
    assert any("checkpoint's 8-bit KV cache" in note for note in result["data"]["notes"])


def test_plan_reads_quantization_file_beside_fetched_config(fleet_file, tmp_path, deploy, checked):
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text(json.dumps(PRICED))
    (model / "hf_quant_config.json").write_text(QUANTIZED)
    text = fleet_file.read_text().replace("  slo:\n", TARGETS, 1)
    fetch = f'      fetch:\n        source: "{model}"\n'
    fleet_file.write_text(text.replace("    model:\n", f"    model:\n{fetch}", 1))
    checked(config=None)

    status, result = deploy("plan", "--fleet", str(fleet_file), *RELEASE)

    assert status == 0
    assert any("checkpoint's 8-bit KV cache" in note for note in result["data"]["notes"])


def test_plan_reads_host_config_when_fetched_config_is_list(
    fleet_file, tmp_path, deploy, checked, fp
):
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("[]")
    fetch = f'      fetch:\n        source: "{model}"\n'
    fleet_file.write_text(fleet_file.read_text().replace("    model:\n", f"    model:\n{fetch}", 1))
    checked()

    status, _ = deploy("plan", "--fleet", str(fleet_file), *RELEASE)

    assert status == 0
    assert any("/srv/models/served-model/config.json" in call[-1] for call in fp.calls)


SHELL_CONFIG = json.dumps({"num_hidden_layers": 2})


@pytest.fixture
def host_read(tmp_path, monkeypatch):
    """Function that reads the host config of a model directory through a local shell."""
    directory = tmp_path / "it's a model"
    directory.mkdir()

    class Shell:
        def __init__(self, *args):
            pass

        def run(self, host, stage, operation, script):
            done = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
            if done.returncode:
                raise RemoteError(host.id, stage, operation, tmp_path / "log")
            return done.stdout.strip()

    monkeypatch.setattr(ssh_commands, "SSH", Shell)
    host = Host("node-1", "NARWHAL_NODE_1_SSH", None, ("engine-1",))

    def read(files):
        for name, content in files.items():
            if content is None:
                (directory / name).mkdir()
            else:
                (directory / name).write_text(content)
        return ssh_commands._host_config({"NARWHAL_MODEL_DIR": str(directory)}, [host])

    return read


@pytest.mark.parametrize(
    ("files", "declared"),
    [
        ({"config.json": SHELL_CONFIG}, False),
        ({"config.json": SHELL_CONFIG, "hf_quant_config.json": QUANTIZED}, True),
        ({"config.json": SHELL_CONFIG, "hf_quant_config.json": None}, False),
        ({"config.json": SHELL_CONFIG, "hf_quant_config.json": "not JSON"}, False),
    ],
    ids=["no-quantization-file", "fp8-kv-cache", "directory", "not-json"],
)
def test_host_config_reads_quantization_file_through_shell(host_read, files, declared):
    config, missing = host_read(files)

    assert (config["num_hidden_layers"], missing) == (2, "")
    assert declares_eight_bit_kv(config) is declared


@pytest.mark.parametrize(
    "own", [None, "", SHELL_CONFIG + " and text"], ids=["missing", "empty", "trailing-text"]
)
def test_host_config_requires_config_json(host_read, own):
    files = {"hf_quant_config.json": QUANTIZED}
    config, missing = host_read(files if own is None else {"config.json": own, **files})

    assert config is None
    assert "holds no" in missing


def test_plan_estimates_from_the_model_option_without_reading_the_host(
    fleet_file, tmp_path, deploy, checked
):
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text(CONFIG)
    checked(config=None)

    status, result = deploy("plan", "--fleet", str(fleet_file), "--model", str(model), *RELEASE)

    assert status == 0
    assert any(str(model / "config.json") in note for note in result["data"]["notes"])


@pytest.mark.parametrize("action", ["plan", "run"])
@pytest.mark.parametrize("named", [True, False], ids=["named", "derived"])
def test_plan_and_run_pass_calibrate_inputs_to_estimate(
    fleet_file, deploy, checked, monkeypatch, action, named
):
    checked(config=None)
    monkeypatch.setattr(ssh_commands.feasibility, "named", lambda env: named)
    given = []
    monkeypatch.setattr(
        ssh_commands,
        "estimate",
        lambda *args, **options: (
            given.append(options.get("inputs", args[-1])) or ssh_commands.Estimated(None, [], 1)
        ),
    )
    monkeypatch.setattr(ssh_commands, "_fetched_config", lambda env: (json.loads(CONFIG), "cfg"))

    status, _ = deploy(action, "--fleet", str(fleet_file), *RELEASE)

    assert status == 1
    assert given
    named_inputs = {
        fact.name for fact, _ in DEPLOY_GRAPH.reruns_of("calibrate") if fact.kind == INPUT
    }
    for inputs in given:
        assert named_inputs <= set(inputs)


@pytest.mark.parametrize("action", ["plan", "run"])
@pytest.mark.parametrize("named", [True, False], ids=["named", "derived"])
def test_plan_and_run_estimate_with_the_gpu_product_and_nvlink_that_inspection_finds(
    fleet_file, deploy, checked, monkeypatch, action, named
):
    checked(config=None)
    monkeypatch.setattr(ssh_commands.feasibility, "named", lambda env: named)
    monkeypatch.setattr(
        ssh_commands.stage_run,
        "planned_topology",
        lambda env, ssh, manifest: topology.Derived(gpu_product="NVIDIA B200", nvlink=True),
    )
    given = []
    monkeypatch.setattr(
        ssh_commands,
        "estimate",
        lambda *args, **options: (
            given.append((options.get("gpu"), options.get("nvlink")))
            or ssh_commands.Estimated(None, [], 1)
        ),
    )
    monkeypatch.setattr(ssh_commands, "_fetched_config", lambda env: (json.loads(CONFIG), "cfg"))

    status, _ = deploy(action, "--fleet", str(fleet_file), *RELEASE)

    assert (status, given) == (1, [("NVIDIA B200", True)])


UNINSPECTED = "node-1 does not hold the release's host image yet"


def targeted(fleet_file, ttft, longest=16384):
    """Set spec.slo.ttftS and calibration lengths up to the longest in the fleet file."""
    targets = f'  slo:\n    ttftS: "{ttft}"\n    tpotS: "1"\n'
    text = fleet_file.read_text().replace("  slo:\n", targets, 1)
    fleet_file.write_text(text.replace("[256, 8192]", f"[1024, {longest}]", 1))


def one_host(fleet_file):
    """Leave node-2 out of the fleet file, so that both engines run on node-1."""
    node = "      - name: node-2\n        destination: deploy@host-b\n"
    fleet_file.write_text(fleet_file.read_text().replace(node, ""))


@pytest.mark.parametrize("action", ["plan", "run"])
def test_plan_and_run_price_prefill_from_nvidia_smi_without_the_host_image(
    fleet_file, deploy, checked, answer, smi, action
):
    one_host(fleet_file)
    targeted(fleet_file, "2.1")
    checked(config=json.dumps(HYBRID_27B), gpus=smi())
    answer("host-a\n", destination=A)

    status, result = deploy(action, "--fleet", str(fleet_file), "--until", "access", *RELEASE)

    assert status == 0, result["errors"]
    estimate = result["data"]["estimate"]
    assert (estimate["verdict"], estimate["prefill_source"]) == ("fits", "gpu_model")
    # Discover gives each of the two engines half of the host's eight GPUs.
    assert estimate["gpus"] == 4
    assert any(UNINSPECTED in note for note in result["data"]["notes"])


PULLED = f"{UNINSPECTED}, which init and the images stage pull"


@pytest.mark.parametrize(
    ("read", "note"),
    [
        (
            False,
            "the estimate prices the fleet's own variables, not the topology discover derives: "
            f"{PULLED}, and nvidia-smi gave no GPUs for the engines; {UNDERIVED}",
        ),
        (
            True,
            f"{PULLED}, so in the estimate, narwhal prices the topology that nvidia-smi gives: "
            "8 GPUs on the engine with the fewest, and KV over ucx_tcp",
        ),
    ],
    ids=["failed-read", "read"],
)
def test_plan_notes_the_topology_that_nvidia_smi_gives_without_the_host_image(
    fleet_file, deploy, checked, smi, read, note
):
    targeted(fleet_file, "12")
    checked(config=json.dumps(HYBRID_27B), gpus=smi() if read else "")

    status, result = deploy("plan", "--fleet", str(fleet_file), *RELEASE)

    assert status == 0, result["errors"]
    assert note in result["data"]["notes"]
    assert result["data"]["estimate"]["transport"] == "ucx_tcp"


@pytest.mark.parametrize("action", ["plan", "run"])
def test_plan_and_run_price_an_unset_transport_between_hosts_as_tcp_without_the_host_image(
    fleet_file, deploy, checked, smi, action
):
    targeted(fleet_file, "1.5")
    checked(config=json.dumps(HYBRID_27B), gpus=smi())

    status, result = deploy(action, "--fleet", str(fleet_file), *RELEASE)

    assert (status, result["status"]) == (1, "failed_gate")
    estimate = result["data"]["estimate"]
    found = (estimate["path"], estimate["transport"], estimate["gpus"])
    assert found == ("network", "ucx_tcp", 8)


@pytest.mark.parametrize("action", ["plan", "run"])
@pytest.mark.parametrize(
    ("gpus", "ttft", "basis"),
    [
        ({}, "0.5", "at 900 TFLOPS for each NVIDIA B200"),
        (
            {"products": ("NVIDIA B200", "NVIDIA L40S") * 4},
            "2.1",
            "at the default 100 TFLOPS for each GPU",
        ),
    ],
    ids=["b200", "two-products"],
)
def test_plan_and_run_refuse_an_exceeding_budget_without_the_host_image(
    fleet_file, deploy, checked, smi, action, gpus, ttft, basis
):
    targeted(fleet_file, ttft)
    checked(config=json.dumps(HYBRID_27B), gpus=smi(**gpus))

    status, result = deploy(action, "--fleet", str(fleet_file), *RELEASE)

    assert (status, result["status"]) == (1, "failed_gate")
    assert basis in messages(result)[0]
    assert not (fleet_file.parent / ".narwhal/runs/first-fleet").exists()


@pytest.mark.parametrize("action", ["plan", "run"])
def test_plan_and_run_price_nvlink_from_nvidia_smi_without_the_host_image(
    fleet_file, deploy, checked, answer, smi, action
):
    one_host(fleet_file)
    targeted(fleet_file, "2.1", 65536)
    checked(config=json.dumps(HYBRID_27B), gpus=smi())
    answer("host-a\n", destination=A)

    status, result = deploy(action, "--fleet", str(fleet_file), "--until", "access", *RELEASE)

    assert status == 0, result["errors"]
    estimate = result["data"]["estimate"]
    assert (estimate["verdict"], estimate["nvlink"]) == ("close", True)


@pytest.mark.parametrize("action", ["plan", "run"])
@pytest.mark.parametrize("matrix", ["", "GPU0 GPU1\nGPU0 X\n"], ids=["absent", "unparsed"])
def test_plan_and_run_without_an_nvlink_matrix_price_the_tcp_transfer_of_one_host(
    fleet_file, deploy, checked, smi, action, matrix
):
    one_host(fleet_file)
    targeted(fleet_file, "2.1", 65536)
    checked(config=json.dumps(HYBRID_27B), gpus=smi(matrix=matrix))

    status, result = deploy(action, "--fleet", str(fleet_file), *RELEASE)

    assert (status, result["status"]) == (1, "failed_gate")
    estimate = result["data"]["estimate"]
    found = (estimate["path"], estimate["transport"], estimate["nvlink"])
    assert found == ("one host", "ucx_tcp", False)
    assert estimate["prefill_source"] == "gpu_model"


@pytest.mark.parametrize("action", ["plan", "run"])
def test_plan_and_run_without_a_ttft_target_read_no_gpu_names(
    fleet_file, deploy, checked, answer, fp, smi, action
):
    checked(config=json.dumps(HYBRID_27B), gpus=smi())
    answer("host-a\n", destination=A)
    answer("host-b\n", destination=B)

    status, result = deploy(action, "--fleet", str(fleet_file), "--until", "access", *RELEASE)

    assert status == 0, result["errors"]
    estimate = result["data"]["estimate"]
    assert (estimate["verdict"], estimate["prefill_source"]) == ("derived", "default")
    assert not any("nvidia-smi" in call[-1] for call in fp.calls)


def test_plan_notes_a_router_on_a_public_address(fleet_file, deploy, checked):
    fleet_file.write_text(fleet_file.read_text().replace("192.0.2.10:8000", "8.8.8.8:8000"))
    checked(a={"addresses": "inet 8.8.8.8/24\n"})

    status, result = deploy("plan", "--fleet", str(fleet_file), *RELEASE)

    assert status == 0
    assert any("8.8.8.8, a public address" in note for note in result["data"]["notes"])


def test_plan_refuses_an_invalid_trial_before_any_host(fleet_file, tmp_path, deploy, fp):
    trial = tmp_path / "trial.json"
    trial.write_text("{}")

    status, result = deploy("plan", "--fleet", str(fleet_file), "--trial", str(trial), *RELEASE)

    assert (status, result["status"]) == (2, "invalid_input")
    assert str(trial) in messages(result)[0]
    assert list(fp.calls) == []


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        (["plan", "--until", "trial"], "--until trial needs --trial"),
        (["plan", "--skip-signature-check"], "--skip-signature-check needs --release-manifest"),
        (["plan", "--target", "kubernetes", "--concurrency", "2"], "--concurrency applies"),
        (["run", "--hosts", A], "--hosts: .* exists"),
        (["run", "--hosts", A, "--target", "kubernetes"], "use them with --target ssh"),
        (["plan", "--reuse-from", "missing", *RELEASE], "missing"),
    ],
    ids=["until-trial", "unsigned", "concurrency", "fleet-exists", "first-run-target", "reuse"],
)
def test_deploy_refuses_conflicting_options(fleet_file, deploy, argv, named):
    status, result = deploy(*argv, "--fleet", str(fleet_file))

    assert status == 2
    assert any(re.search(named, message) for message in messages(result))


def test_run_until_access_logs_in_to_each_host_and_records_the_run(fleet_file, accessed):
    data = accessed["data"]

    assert data["ran"] == ["access[node-1]", "access[node-2]"]
    assert (fleet_file.parent / ".narwhal/runs/first-fleet/run.json").is_file()


def test_run_until_images_records_the_release_images_each_host_holds(
    fleet_file, deploy, checked, answer, manifest
):
    images = {**manifest.images, "engine-vllm": manifest.engines["vllm"]}
    pulled = PLATFORM + "".join(f"narwhal-image {n} {i.digest}\n" for n, i in images.items())
    checked()
    answer("host-a\n", destination=A)
    answer("host-b\n", destination=B)
    answer(pulled, destination=A)
    answer(pulled, destination=B)

    status, result = deploy("run", "--fleet", str(fleet_file), "--until", "images", *RELEASE)

    assert status == 0
    assert result["data"]["ran"][2:] == ["images[node-1]", "images[node-2]"]


def test_run_stops_before_any_stage_when_a_host_check_fails(fleet_file, deploy, checked):
    checked(b={"info": '["name=userns"]'})

    status, result = deploy("run", "--fleet", str(fleet_file), "--until", "access", *RELEASE)

    assert (status, result["status"]) == (1, "failed_gate")
    assert not (fleet_file.parent / ".narwhal/runs/first-fleet").exists()
    assert any(
        note.startswith("no first-token budget estimate") for note in result["data"]["notes"]
    )


def test_run_stopped_by_a_host_check_prints_the_estimate_notes(fleet_file, checked, capsys):
    checked(b={"info": '["name=userns"]'})

    status = command.main(
        ["deploy", "run", "--fleet", str(fleet_file), "--until", "access", *RELEASE]
    )

    assert status == 1
    assert "Note: no first-token budget estimate" in capsys.readouterr().out


def test_run_reports_the_stage_that_failed_with_its_recovery(fleet_file, deploy, checked, answer):
    checked()
    answer(stderr="narwhal-host: the shell is gone\n", returncode=1, destination=A)
    answer("host-b\n", destination=B)

    status, result = deploy("run", "--fleet", str(fleet_file), "--until", "access", *RELEASE)

    assert (status, result["status"]) == (4, "error")
    assert result["data"]["failed_stage"] == "access[node-1]"
    assert "the shell is gone" in messages(result)[0]
    assert result["errors"][0]["context"]["recovery"].startswith("https://")


def test_run_prints_plain_lines_outside_json_mode(fleet_file, checked, answer, capsys):
    checked()
    answer("host-a\n", destination=A)
    answer("host-b\n", destination=B)

    status = command.main(
        ["deploy", "run", "--fleet", str(fleet_file), "--until", "access", *RELEASE]
    )

    assert status == 0
    out = capsys.readouterr().out
    assert "reached access; 2 stage instances ran." in out
    assert "Note: no first-token budget estimate" in out


def test_run_records_the_estimate_notes_in_json_mode(accessed):
    assert any(
        note.startswith("no first-token budget estimate") for note in accessed["data"]["notes"]
    )


def test_status_lists_each_container_the_run_never_recorded(fleet_file, accessed, deploy, answer):
    run_id = accessed["data"]["run_id"]
    answer(f"run narwhal-{run_id}-router running {'c' * 64}\n", destination=A)
    answer("", destination=B)

    status, result = deploy("status", "--fleet", str(fleet_file))

    assert status == 0
    assert result["data"]["unrecorded"] == [
        {
            "host": "node-1",
            "name": "router",
            "container": f"narwhal-{run_id}-router",
            "running": True,
        }
    ]


def test_status_warns_when_a_host_does_not_answer_the_search(fleet_file, accessed, deploy, answer):
    answer("", destination=A)
    answer(stderr="narwhal-host: docker is gone\n", returncode=1, destination=B)

    status, result = deploy("status", "--fleet", str(fleet_file))

    assert status == 0
    assert result["data"]["unrecorded"] is None


def test_status_of_a_run_that_stopped_at_a_failed_stage_exits_1(
    fleet_file, deploy, checked, answer
):
    checked()
    answer(stderr="narwhal-host: no\n", returncode=1, destination=A)
    answer("host-b\n", destination=B)
    deploy("run", "--fleet", str(fleet_file), "--until", "access", *RELEASE)
    answer("", destination=A)
    answer("", destination=B)

    status, _ = deploy("status", "--fleet", str(fleet_file))

    assert status == 1


@pytest.fixture
def recorded(fleet_file, write_record, entry):
    """Function that writes the run record of the default run directory of the fleet."""

    def write(*entries, target="ssh"):
        return write_record(
            *entries, directory=fleet_file.parent / ".narwhal/runs/first-fleet", target=target
        )

    return write


ENGINE = {"name": "engine-1", "host": "node-1", "container_id": "e" * 64, "started_at": "t"}


@pytest.mark.parametrize(
    ("host", "states", "expected"),
    [
        ("node-1", {A: "running"}, {"name": "engine-1", "host": "node-1", "stopped": True}),
        ("node-1", {A: "gone"}, {"name": "engine-1", "host": "node-1", "stopped": False}),
        (
            "node-9",
            {A: "gone", B: "gone"},
            {"name": "engine-1", "host": "node-9", "stopped": False, "host_left": True},
        ),
    ],
    ids=["running", "gone", "host-left"],
)
def test_down_removes_each_recorded_engine_container(
    fleet_file, recorded, entry, deploy, answer, host, states, expected
):
    recorded(
        entry("engine-start", "engine-1", scope="engine", processes=[{**ENGINE, "host": host}])
    )
    answer("", destination=A)
    answer("", destination=B)
    for destination, state in states.items():
        answer(state + "\n", destination=destination)

    status, result = deploy("down", "--fleet", str(fleet_file))

    assert status == 0
    assert result["data"]["processes"] == [expected]


def test_down_removes_the_monitoring_stack_and_its_unrecorded_containers(
    fleet_file, recorded, entry, deploy, answer, run_id
):
    stack = {"host": "node-1", "containers": {"prometheus": "p" * 12, "grafana": "g" * 12}}
    recorded(entry("monitoring", products={"monitoring_identity": stack}))
    answer(f"true {'p' * 12}\n", destination=A)
    where = f"/home/deploy/Narwhal-deploy/{run_id}/runs/observability"
    answer(
        f"stack renderer exited {'r' * 64} {where}\nstack other running x /elsewhere\n",
        destination=A,
    )
    answer("", destination=B)
    answer("", destination=A)

    status, result = deploy("down", "--fleet", str(fleet_file))

    assert status == 0
    assert result["data"]["processes"] == [
        {
            "name": "monitoring",
            "host": "node-1",
            "stopped": True,
            "removed": ["prometheus"],
            "removed_exited": ["r" * 64],
        }
    ]


def test_down_prints_a_line_for_each_process(fleet_file, recorded, entry, answer, capsys):
    recorded(entry("engine-start", "engine-1", scope="engine", processes=[ENGINE]))
    answer("", destination=A)
    answer("", destination=B)
    answer("running\n", destination=A)

    assert command.main(["deploy", "down", "--fleet", str(fleet_file)]) == 0
    assert "engine-1 on node-1: stopped" in capsys.readouterr().out


def test_down_refuses_a_run_another_runner_holds(fleet_file, recorded, deploy):
    run = recorded()

    with run_record.locked(run):
        status, result = deploy("down", "--fleet", str(fleet_file))

    assert (status, result["status"]) == (4, "error")
    assert "another runner holds this run" in messages(result)[0]


def test_down_refuses_the_run_of_another_target(fleet_file, recorded, deploy):
    recorded(target="kubernetes")

    status, result = deploy("down", "--fleet", str(fleet_file))

    assert status == 2
    assert "kubernetes run" in messages(result)[0]


def test_access_logs_in_to_each_host_with_its_pinned_key(fleet_file, inventory, deploy, answer):
    answer("host-a\n", destination=A)
    answer("host-b\n", destination=B)

    status, result = deploy("access", "--fleet", str(fleet_file), "--hosts", str(inventory))

    assert status == 0
    assert result["data"]["hosts"] == [
        {"id": "node-1", "roles": ["engine-1", "router"]},
        {"id": "node-2", "roles": ["engine-2"]},
    ]


@pytest.mark.parametrize(
    ("argv", "forward"),
    [
        (["--forward", "18000:8000"], "127.0.0.1:18000:127.0.0.1:8000"),
        (
            ["--forward", "18000:8000", "--remote-address", "2001:db8::1"],
            "127.0.0.1:18000:[2001:db8::1]:8000",
        ),
    ],
    ids=["ipv4", "ipv6"],
)
def test_tunnel_forwards_each_local_port_to_the_role_host(
    fleet_file, inventory, answer, fp, argv, forward
):
    answer(destination=A)

    status = command.main(
        ["deploy", "tunnel", "--fleet", str(fleet_file), "--hosts", str(inventory), *argv]
    )

    assert status == 0
    assert forward in fp.calls[0]


@pytest.mark.parametrize(
    "argv",
    [
        ["--forward", "18000:8000", "--forward", "18000:9090"],
        ["--forward", "18000:8000", "--role", "witness"],
    ],
    ids=["same-local-port", "no-such-role"],
)
def test_tunnel_refuses_a_port_or_role_it_cannot_forward(fleet_file, inventory, argv, capsys):
    status = command.main(
        ["deploy", "tunnel", "--fleet", str(fleet_file), "--hosts", str(inventory), *argv]
    )

    assert status == 2
    assert "deploy tunnel" in capsys.readouterr().err


def test_a_tunnel_whose_ssh_fails_exits_1(fleet_file, inventory, answer):
    answer(returncode=255, destination=A)

    argv = ["deploy", "tunnel", "--fleet", str(fleet_file), "--hosts", str(inventory)]

    assert command.main([*argv, "--forward", "18000:8000"]) == 1


def test_shell_opens_a_login_shell_on_the_role_host(fleet_file, inventory, answer, fp):
    answer(destination=B)

    argv = ["deploy", "shell", "--fleet", str(fleet_file), "--hosts", str(inventory)]

    assert command.main([*argv, "--role", "engine-2"]) == 0
    assert fp.calls[0][-1] == "sh -c 'exec bash -l'"


@pytest.mark.parametrize("action", ["shell", "transfer-measure", "fabric"])
def test_a_command_of_a_recorded_run_reads_no_inventory(fleet_file, recorded, monkeypatch, action):
    run = recorded()
    called = []
    monkeypatch.setitem(
        deploy_cli.__dict__,
        {"shell": "shell_command", "transfer-measure": "transfer_measure_command"}.get(
            action, "fabric_command"
        ),
        lambda args, hosts, env: called.append((args.run.resolve(), hosts)) or 0,
    )
    options = {"shell": ["--role", "router"], "fabric": ["--groups", "g.json", "--out", "o"]}
    options["transfer-measure"] = ["--out", "o"]

    status = command.main(["deploy", action, "--fleet", str(fleet_file), *options[action]])

    assert status == 0
    assert called == [(run, [])]


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        ([], ["--hosts", "--known-hosts", "--model"]),
        (
            ["--hosts", A, "--known-hosts", "k", "--model", "/m", "--skip-signature-check"],
            ["--release-manifest"],
        ),
        (["--run", "r", "--engine-count", "2"], ["--run applies", "--engine-count applies"]),
    ],
    ids=["missing", "unsigned", "local-options"],
)
def test_init_names_each_option_it_needs_or_refuses(tmp_path, monkeypatch, deploy, argv, named):
    monkeypatch.chdir(tmp_path)

    status, result = deploy("init", *argv)

    assert status == 2
    assert [name for name in named if not any(name in m for m in messages(result))] == []


def test_cache_groups_refuses_two_layouts_of_one_role(tmp_path, monkeypatch, deploy):
    monkeypatch.chdir(tmp_path)
    layouts = ["--cache-layout", "engine-1=a.json", "--cache-layout", "engine-1=b.json"]

    status, result = deploy("cache-groups", "--run", "r", "--out", "o", *layouts)

    assert status == 2
    assert "--cache-layout" in messages(result)[0]


def test_cache_groups_reads_the_launch_config_of_the_recorded_discover(
    tmp_path, monkeypatch, write_record, entry, deploy
):
    monkeypatch.chdir(tmp_path)
    run = write_record(entry("discover"))
    config = run / "stages/discover/fleet/attempt-1/config"
    config.mkdir(parents=True)
    (config / "deployment.env").write_text("")
    found = {}

    def derive(launch_config, layouts, records, roles, out):
        found["launch_config"] = launch_config
        return {"groups": []}

    monkeypatch.setattr(ssh_commands.cache_groups, "derive", derive)
    monkeypatch.setattr(ssh_commands.stage_run, "recorded_roles", lambda run: {})

    status, _ = deploy("cache-groups", "--run", str(run), "--out", "o")

    assert status == 0
    assert found["launch_config"] == config / "engine-launch.local.json"


IDENTITY = {"host": "node-1", "container_id": "e" * 64, "started_at": "t"}
STARTED = {
    "processes": [{"name": "engine-1", **IDENTITY}],
    "products": {"engine_identity": IDENTITY},
}


@pytest.mark.parametrize(
    ("inspected", "code", "state"),
    [("true t", 0, "holds"), ("gone", 3, "gone")],
    ids=["running", "gone"],
)
def test_status_checks_each_recorded_engine_on_its_host(
    fleet_file, recorded, entry, deploy, answer, inspected, code, state
):
    recorded(entry("engine-start", "engine-1", scope="engine", **STARTED))
    answer(inspected, destination=A, script="State.StartedAt")
    answer(destination=A, script="docker ps --all")
    answer(destination=B, script="docker ps --all")

    status, result = deploy("status", "--fleet", str(fleet_file))

    assert status == code
    assert [(row["key"], row["state"]) for row in result["data"]["live"]] == [
        ("engine_identity[engine-1]", state)
    ]


def test_status_reads_a_locked_run_without_recording(fleet_file, recorded, entry, deploy, answer):
    run = recorded(entry("engine-start", "engine-1", scope="engine", **STARTED))
    answer("true t", destination=A, script="State.StartedAt")
    answer(destination=A, script="docker ps --all")
    answer(destination=B, script="docker ps --all")

    with run_record.locked(run):
        status, result = deploy("status", "--fleet", str(fleet_file))

    assert status == 0
    assert result["data"]["locked"] is True


def test_down_removes_an_engine_container_the_run_never_recorded(
    fleet_file, recorded, entry, deploy, answer
):
    recorded(entry("engine-prepare", "engine-1", scope="engine"))
    answer(destination=A, script="docker ps --all")
    answer(destination=B, script="docker ps --all")
    answer(f"true {'d' * 64}\n", destination=A, script="engine-prepare/engine-1/attempt-")
    answer(destination=B, script="engine-prepare/engine-2/attempt-")

    status, result = deploy("down", "--fleet", str(fleet_file))

    assert status == 0
    assert result["data"]["processes"] == [
        {"name": "engine-1", "host": "node-1", "stopped": True, "removed_unrecorded": ["d" * 64]}
    ]


def test_plan_ignores_non_utf_8_quantization_file(fleet_file, tmp_path, deploy, checked):
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text(json.dumps(PRICED))
    (model / "hf_quant_config.json").write_bytes(b"\xff\xfe{}")
    fleet_file.write_text(fleet_file.read_text().replace("  slo:\n", TARGETS, 1))
    checked(config=None)

    status, result = deploy("plan", "--fleet", str(fleet_file), "--model", str(model), *RELEASE)

    assert status == 0, result["errors"]


def test_plan_refuses_empty_kv_cache_dtype(fleet_file, deploy, checked):
    launched(fleet_file, ("NARWHAL_KV_CACHE_DTYPE", '""'))
    checked()

    status, result = deploy("plan", "--fleet", str(fleet_file), *RELEASE)

    assert (status, result["status"]) == (1, "failed_gate"), result


@pytest.mark.parametrize("backend", ["vllm", "sglang", "trtllm"])
@pytest.mark.parametrize("dtype", [None, "", "auto", "fp8", "fp8_e4m3", "FP8", " fp8"])
def test_plan_and_discovery_refuse_same_kv_cache_dtypes(backend, dtype):
    env = {"NARWHAL_ENGINE_BACKEND": backend, "NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB": "2"}
    if dtype is not None:
        env["NARWHAL_KV_CACHE_DTYPE"] = dtype
    engine = load(backend).engine_launcher()
    facts = {"packages": PACKAGES[backend], "image_environment": {}, "max_model_len": 32768}
    setting = partial(ssh_commands.discovery.value, env, 1)
    try:
        engine.validate_runtime(engine.discovered_runtime(facts, setting, CONNECTORS[backend]))
    except ValueError:
        refused = True
    else:
        refused = False

    assert bool(ssh_commands._kv_cache_refusal(env)) is refused
