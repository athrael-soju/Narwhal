"""Tests for the fleet and secrets files written by narwhal deploy init for SSH hosts."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
import yaml

import narwhal
from narwhal.backends import load, names
from narwhal.deployment.spec import deploy_init, fleet_spec, release_manifest
from narwhal.deployment.spec.deploy_init import Model

CONFIG = {"max_position_embeddings": 32768, "torch_dtype": "bfloat16"}
TREE = "a" * 64


@pytest.fixture(scope="module", autouse=True)
def backends():
    """Every engine backend, loaded before the tests run."""
    for name in names():
        load(name)


@pytest.fixture
def host(fp, release):
    """Function that registers the ssh answers of one inspected host."""

    def answer(destination, found, *, home="/home/deploy", tree=TREE, image=None):
        prefix = ["ssh", fp.any(), destination]
        pulled = image or release.images[release_manifest.HOST].digest
        fp.register(
            [*prefix, fp.regex(r"(?s).*narwhal-platform.*")],
            stdout=f"narwhal-platform linux/amd64\nnarwhal-image narwhal-host {pulled}\n"
            f"narwhal-home {home}\n",
        )
        fp.register([*prefix, fp.regex(r"(?s).*gpu_devices.*")], stdout=json.dumps(found))
        files = [{"path": "config.json", "sha256": tree}]
        fp.register(
            [*prefix, fp.regex(r"(?s).*Checkpoint inspection failed.*")],
            stdout=json.dumps({"model_tree_sha256": tree, "files": files}),
        )

    return answer


@pytest.fixture
def init(tmp_path, monkeypatch, known_hosts, manifest_file):
    """Function that runs the SSH init into the test directory."""
    monkeypatch.chdir(tmp_path)

    def run(hosts, model="/models/test-model", **options):
        options.setdefault("known_hosts", str(known_hosts))
        options.setdefault("release_file", manifest_file)
        return deploy_init.ssh_init(tmp_path / "narwhal-fleet.yaml", hosts, model, **options)

    return run


@pytest.fixture
def two_hosts(host, observation):
    """Two inspected GPU hosts, as a --hosts argument."""
    host("deploy@a", observation("10.0.0.1", model=CONFIG))
    host("deploy@b", observation("10.0.0.2", model=CONFIG))
    return ["deploy@a,deploy@b"]


def test_ssh_init_writes_a_fleet_that_plan_accepts_as_written(init, two_hosts, tmp_path):
    written = init(two_hosts)

    loaded = fleet_spec.load(written.out, target="ssh")
    assert loaded.env["NARWHAL_NODE_1_SSH"] == "deploy@a"
    assert loaded.env["NARWHAL_NODE_2_SSH"] == "deploy@b"
    assert loaded.env["NARWHAL_ROUTER_URL"] == "http://10.0.0.1:8000"
    assert loaded.env["NARWHAL_MODEL_DIR"] == "/models/test-model"
    assert loaded.env["NARWHAL_RUN_DIR"] == "/home/deploy/narwhal/runs"
    assert loaded.env["NARWHAL_CONTEXT_LENGTH"] == str(deploy_init.TCP_CONTEXT)
    assert loaded.env["NARWHAL_FLEET_NAME"] == deploy_init.FLEET_NAME
    assert written.out == tmp_path / "narwhal-fleet.yaml"
    assert written.secrets == tmp_path / "narwhal-fleet-secrets.yaml"


def test_ssh_init_writes_both_files_private_with_a_new_router_token(init, two_hosts):
    written = init(two_hosts)

    secrets = yaml.safe_load(written.secrets.read_text())
    assert written.secret_names == ["attestationKey", "routerToken"]
    assert set(secrets) == {"attestationKey", "routerToken"}
    assert len(secrets["routerToken"]) == 64
    assert len(secrets["attestationKey"]) == 64
    assert secrets["attestationKey"] != secrets["routerToken"]
    for path in (written.out, written.secrets):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert secrets["routerToken"] not in json.dumps(written.data())


def test_ssh_init_reports_each_value_with_its_source(init, two_hosts, release):
    written = init(two_hosts, engine_key=True, name="prod")

    data = written.data()
    values = {row["name"]: row for row in data["values"]}
    assert values["spec.engines.image"]["value"] == release.engines["vllm"].reference
    assert values["spec.engines.model.treeSha256"]["value"] == TREE
    assert values["spec.ssh.monitoring.fleetName"] == {
        "name": "spec.ssh.monitoring.fleetName",
        "value": "prod",
        "source": "--name: the fleet label of every series, and the name of the fleet's run "
        "directory",
    }
    assert data["secrets"]["names"] == ["attestationKey", "engineKey", "routerToken"]
    assert data["next"] == [
        "narwhal deploy plan --fleet "
        + str(written.out)
        + " --release-manifest "
        + str(written.out.with_name(release_manifest.FILE_NAME))
        + " --skip-signature-check"
    ]
    assert dict(written.facts)["Engines"].endswith("KV over ucx_tcp")
    assert written.warnings == []


def test_ssh_init_comments_each_value_with_its_source(init, two_hosts):
    written = init(two_hosts)

    text = written.out.read_text()
    assert text.startswith("# narwhal deploy init wrote this NarwhalFleet")
    assert "# From: --hosts\n" in text
    assert "# From: the release manifest's tested vllm engine image\n" in text


def test_ssh_init_writes_the_backend_transport_and_engine_launch_entries(init, host, observation):
    host("deploy@a", observation("10.0.0.1", gpus=4, model={**CONFIG, "torch_dtype": "float32"}))

    written = init(["deploy@a"], backend="sglang", transport="ucx_tcp")

    env = fleet_spec.load(written.out, target="ssh").env
    assert env["NARWHAL_ENGINE_BACKEND"] == "sglang"
    assert env["NARWHAL_TRANSFER_TRANSPORT"] == "ucx_tcp"
    assert env["NARWHAL_CONTEXT_LENGTH"] == str(deploy_init.TCP_CONTEXT)
    assert env["NARWHAL_MODEL_DTYPE"] == "bfloat16"
    assert env["NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB"] == "2"
    assert env["NARWHAL_CALIBRATION_INPUT_TOKENS"] == "256,4096,8184"
    assert env["NARWHAL_NODE_1_SSH"] == env["NARWHAL_NODE_2_SSH"] == "deploy@a"
    assert any("float32" in note for note in written.notes)
    assert "engineKey" in written.secret_names


def test_ssh_init_places_a_router_pair_on_three_hosts(init, two_hosts, host, observation):
    host("deploy@c", observation("10.0.0.3", gpus=0))

    written = init([*two_hosts, "deploy@c"], router_pair=True)

    env = fleet_spec.load(written.out, target="ssh").env
    assert env["NARWHAL_STANDBY_ROUTER_SSH"] == "deploy@b"
    assert env["NARWHAL_STANDBY_ROUTER_URL"] == "http://10.0.0.2:8000"
    assert env["NARWHAL_LOAD_BALANCER_URL"] == "http://10.0.0.3:8080"
    assert env["NARWHAL_WITNESS_URL"] == "http://10.0.0.3:8470"
    assert "NARWHAL_NODE_3_SSH" not in env
    assert "# From --router-pair: the standby router runs on node-2" in written.out.read_text()
    assert "Hosts" in dict(written.facts)
    assert "node-3 (no GPU, no engine)" in dict(written.facts)["Hosts"]


def test_ssh_init_names_each_engine_host_with_gpus_per_engine(init, host, observation):
    host("deploy@a", observation("10.0.0.1", gpus=4, model=CONFIG))
    host("deploy@b", observation("10.0.0.2", gpus=2, model=CONFIG))

    written = init(["deploy@a", "deploy@b"], gpus_per_engine=2)

    document = yaml.safe_load(written.out.read_text())
    assert document["spec"]["engines"]["gpusPerEngine"] == 2
    assert [node["node"] for node in document["spec"]["engines"]["nodes"]] == [
        "node-1",
        "node-2",
        "node-1",
    ]
    fleet_spec.load(written.out, target="ssh")


def test_ssh_init_serves_on_the_interface_it_is_given(init, host, observation):
    host("deploy@a", observation("10.0.0.1", hca=True, fabric="11.0.0.1", model=CONFIG))
    host("deploy@b", observation("10.0.0.2", hca=True, fabric="11.0.0.2", model=CONFIG))

    written = init(["deploy@a", "deploy@b"], interface="ib0")

    env = fleet_spec.load(written.out, target="ssh").env
    assert env["NARWHAL_FABRIC_INTERFACE"] == "ib0"
    assert env["NARWHAL_ROUTER_URL"] == "http://11.0.0.1:8000"
    assert dict(written.facts)["Engines"].endswith("KV over ucx_rdma")
    [warning] = written.warnings
    assert "11.0.0.1, a public address" in warning
    assert "ib0's on node-1, which --interface names" in warning


def test_ssh_init_writes_no_fabric_interface_for_a_bridge_over_tcp(init, host, observation):
    for name, address in (("a", "10.0.0.1"), ("b", "10.0.0.2")):
        found = observation(address, model=CONFIG)
        found["bridges"] = ["eth0"]
        host(f"deploy@{name}", found)

    written = init(["deploy@a", "deploy@b"], interface="eth0")

    env = fleet_spec.load(written.out, target="ssh").env
    assert "NARWHAL_FABRIC_INTERFACE" not in env
    assert any("eth0 is a bridge on node-1, node-2" in note for note in written.notes)


def test_ssh_init_gives_each_engine_its_directories_when_the_homes_differ(init, host, observation):
    host("deploy@a", observation("10.0.0.1", model=CONFIG), home="/home/a")
    host("deploy@b", observation("10.0.0.2", model=CONFIG), home="/home/b")

    written = init(["deploy@a", "deploy@b"])

    env = fleet_spec.load(written.out, target="ssh").env
    assert env["NARWHAL_NODE_2_RUN_DIR"] == "/home/b/narwhal/runs"
    assert env["NARWHAL_NODE_1_MODEL_DIR"] == "/models/test-model"
    assert "NARWHAL_RUN_DIR" not in env


@pytest.mark.parametrize(
    ("hosts", "options", "error", "cause"),
    [
        (["deploy@a"], {"name": "Prod"}, ValueError, "--name Prod"),
        (["deploy@a,deploy@b"], {"router_pair": True}, ValueError, "needs 3 hosts or more, not 2"),
        (["deploy@a"], {"known_hosts": "missing"}, ValueError, "--known-hosts missing"),
        (["deploy@a"], {"model_token_env": "NARWHAL_TEST_UNSET"}, ValueError, "is unset or empty"),
        (["deploy@a", "deploy@a"], {}, ValueError, "names a host more than once"),
        ([" , "], {}, ValueError, "--hosts: name each engine host"),
    ],
    ids=["name", "pair-hosts", "known-hosts", "token-env", "duplicate", "no-hosts"],
)
def test_ssh_init_refuses_options_before_it_reaches_a_host(
    init, monkeypatch, fp, hosts, options, error, cause
):
    monkeypatch.delenv("NARWHAL_TEST_UNSET", raising=False)

    with pytest.raises(error, match=cause):
        init(hosts, **options)

    assert not fp.calls


@pytest.mark.parametrize("existing", ["narwhal-fleet.yaml", "narwhal-fleet-secrets.yaml"])
def test_ssh_init_never_overwrites_a_file(init, tmp_path, existing):
    (tmp_path / existing).write_text("kept")

    with pytest.raises(FileExistsError, match=existing):
        init(["deploy@a"])

    assert [path.name for path in tmp_path.glob("narwhal-fleet*")] == [existing]


def test_ssh_init_refuses_an_out_path_in_a_missing_directory(tmp_path, known_hosts):
    with pytest.raises(ValueError, match="create the directory"):
        deploy_init.ssh_init(
            tmp_path / "missing" / "fleet.yaml", ["deploy@a"], "/m", known_hosts=str(known_hosts)
        )


def test_ssh_init_refuses_a_manifest_of_another_release(init, tmp_path, release_of):
    other = tmp_path / "other.json"
    other.write_bytes(release_of("0.0.1").encode())

    with pytest.raises(ValueError, match=f"for 0.0.1, but this Narwhal is {narwhal.__version__}"):
        init(["deploy@a"], release_file=other)


def gpu_host(address, **options):
    """Observation options of a GPU host that holds the model."""
    return {"address": address, "model": CONFIG, **options}


@pytest.mark.parametrize(
    ("found", "options", "cause"),
    [
        ([gpu_host("10.0.0.1"), gpu_host("10.0.0.2", product="A100")], {}, "need one GPU product"),
        ([gpu_host("10.0.0.1", gpus=0), gpu_host("10.0.0.2", gpus=0)], {}, "none of --hosts has"),
        ([gpu_host("10.0.0.1"), gpu_host("10.0.0.2")], {"transport": "ucx_rdma"}, "no ACTIVE HCA"),
        ([gpu_host("10.0.0.1"), gpu_host("10.0.0.2", model=None)], {}, "node-2 holds no config"),
        ([gpu_host("10.0.0.1"), gpu_host("10.0.0.2", tree="b" * 64)], {}, "differs .* at config"),
        (
            [gpu_host("10.0.0.1"), gpu_host("10.0.0.2", gpus=3)],
            {"gpus_per_engine": 2},
            "--gpus-per",
        ),
        ([gpu_host("10.0.0.1"), gpu_host("10.0.0.2")], {"interface": "eth9"}, "no interface eth9"),
        (
            [gpu_host("10.0.0.1", hca=True, fabric="fe80::1"), gpu_host("10.0.0.2")],
            {"interface": "ib0"},
            "ib0 on node-1 holds no global address",
        ),
        (
            [gpu_host("10.0.0.1", hca=True, fabric="10.1.0.1"), gpu_host("10.0.0.2")],
            {"interface": "eth0", "transport": "ucx_rdma"},
            "has no ACTIVE HCA port",
        ),
        ([gpu_host("10.0.0.1"), gpu_host("10.0.0.2", gpus=0)], {}, "has no GPU and takes no role"),
        ([gpu_host("10.0.0.1")], {"backend": "llamacpp"}, "pins no engine image for backend"),
        ([gpu_host("10.0.0.1", image="sha256:" + "0" * 64)], {}, "release manifest does not"),
        ([gpu_host("10.0.0.1", home="~")], {}, "reported no home directory"),
        ([gpu_host("fe80::1")], {}, "node-1 has no default route"),
    ],
    ids=[
        "products",
        "no-gpus",
        "rdma-without-hca",
        "no-config",
        "checkpoint-differs",
        "gpus-per-engine",
        "missing-interface",
        "interface-without-address",
        "rdma-interface-without-port",
        "idle-host",
        "untested-backend",
        "host-image",
        "home",
        "default-route",
    ],
)
def test_ssh_init_refuses_hosts_the_fleet_cannot_run_on(
    init, host, observation, tmp_path, found, options, cause
):
    destinations = []
    for n, settings in enumerate(found, start=1):
        settings = dict(settings)
        answers = {key: settings.pop(key) for key in ("home", "tree", "image") if key in settings}
        host(f"deploy@{n}", observation(settings.pop("address"), **settings), **answers)
        destinations.append(f"deploy@{n}")

    with pytest.raises(ValueError, match=cause):
        init(destinations, **options)

    assert list(tmp_path.glob("narwhal-fleet*")) == []


def test_ssh_init_refuses_hosts_that_share_a_gpu(init, host, observation, tmp_path):
    for n, uuids in enumerate((["GPU-a", "GPU-b"], ["GPU-b"]), start=1):
        found = observation(f"10.0.0.{n}", gpus=len(uuids), model=CONFIG)
        for gpu, uuid in zip(found["gpus"], uuids, strict=True):
            gpu["uuid"] = uuid
        host(f"deploy@{n}", found)

    with pytest.raises(ValueError, match="node-1 and node-2 report the same GPU, GPU-b"):
        init(["deploy@1", "deploy@2"])

    assert list(tmp_path.glob("narwhal-fleet*")) == []


def test_ssh_init_names_every_host_without_the_checkpoint(init, host, observation):
    for n in (1, 2, 3):
        host(f"deploy@{n}", observation(f"10.0.0.{n}", model=CONFIG if n == 1 else None))

    with pytest.raises(ValueError, match=r"node-2, node-3 hold no config\.json there"):
        init(["deploy@1", "deploy@2", "deploy@3"])


@pytest.mark.parametrize(
    ("argument", "directory", "fetch", "name"),
    [
        ("/models/qwen", "/models/qwen", None, "qwen"),
        ("/models/qwen/config.json", "/models/qwen", None, "qwen"),
        ("hf://org/qwen-7b", None, "hf://org/qwen-7b", "qwen-7b"),
        ("s3://bucket/models/qwen", None, "s3://bucket/models/qwen", "qwen"),
    ],
)
def test_model_reads_a_checkpoint_directory_or_a_source(argument, directory, fetch, name):
    model = Model.read(argument)

    assert (model.directory, model.fetch, model.name) == (directory, fetch, name)


@pytest.mark.parametrize(
    ("argument", "cause"),
    [
        (None, "--model: name the checkpoint directory"),
        ("models/qwen", "absolute path"),
        ("/models/a,b", "without ':' or ','"),
        ("hf://", "--model hf://: "),
    ],
)
def test_model_refuses_an_argument_that_names_no_checkpoint(argument, cause):
    with pytest.raises(ValueError, match=cause):
        Model.read(argument)


@pytest.mark.parametrize(
    ("config", "transport", "placement", "context", "source"),
    [
        (
            {"max_position_embeddings": 4096},
            "ucx_rdma",
            {},
            4096,
            "cfg: max_position_embeddings 4096",
        ),
        ({"max_position_embeddings": 131072}, "ucx_rdma", {}, 16384, "capped at 16384"),
        (
            {"text_config": {"max_position_embeddings": 32768}},
            "ucx_tcp",
            {},
            8192,
            "Init caps the context at 8192 over ucx_tcp between hosts, where the KV connector",
        ),
        (
            CONFIG,
            "ucx_tcp",
            {"one_machine": True},
            8192,
            "Init caps the context at 8192 over ucx_tcp on one SSH host where its probe does",
        ),
        (CONFIG, "ucx_tcp", {"one_machine": True, "nvlink": True}, 16384, "with NVLink"),
        (CONFIG, "ucx_tcp", {"nvlink": True}, 8192, "between hosts"),
        (None, "ucx_rdma", {}, 16384, "give --model to read the model's own"),
    ],
    ids=["model", "launch-cap", "two-hosts", "one-host", "one-host-nvlink", "nvlink-hosts", "none"],
)
def test_context_length_caps_the_model_context_where_the_kv_leaves_the_gpus(
    config, transport, placement, context, source
):
    found, where = deploy_init.context_length(config, "cfg", transport, **placement)

    assert found == context
    assert source in where


@pytest.mark.parametrize("declared", [4096, 8192], ids=["below-cap", "at-cap"])
def test_context_length_keeps_a_ucx_tcp_context_at_or_below_the_cap(declared):
    config = {"max_position_embeddings": declared}

    found = deploy_init.context_length(config, "cfg", "ucx_tcp")

    assert found == (declared, f"cfg: max_position_embeddings {declared}")


@pytest.mark.parametrize(
    ("hosts", "nvlink", "context", "source"),
    [
        (["deploy@a"], True, "16384", "with NVLink"),
        (["deploy@a"], False, str(deploy_init.TCP_CONTEXT), "does not show NVLink"),
        (["deploy@a", "deploy@b"], True, str(deploy_init.TCP_CONTEXT), "between hosts"),
    ],
    ids=["one-host-nvlink", "one-host", "two-hosts-nvlink"],
)
def test_ssh_init_keeps_the_model_context_only_on_one_host_with_nvlink(
    init, host, observation, hosts, nvlink, context, source
):
    for number, name in enumerate(hosts, 1):
        host(name, observation(f"10.0.0.{number}", gpus=4, model=CONFIG, nvlink=nvlink))

    written = init(hosts)

    env = fleet_spec.load(written.out, target="ssh").env
    assert env["NARWHAL_CONTEXT_LENGTH"] == context
    assert "NARWHAL_TRANSFER_TRANSPORT" not in env
    sources = [row["source"] for row in written.data()["values"] if "CONTEXT" in row["name"]]
    assert any(source in found for found in sources)


@pytest.mark.parametrize(
    ("context", "shortfall", "lengths"),
    [(8192, 0, [256, 4096, 8190]), (8192, 6, [256, 4096, 8184]), (300, 0, [150, 256, 298])],
)
def test_calibration_lengths_take_short_middle_and_longest_inputs(context, shortfall, lengths):
    assert deploy_init.calibration_lengths(context, shortfall) == lengths


def test_fitting_keeps_the_lengths_below_the_context_or_half_of_it():
    assert deploy_init.fitting([512, 4096, 8192], 4096) == [512]
    assert deploy_init.fitting([512], 300) == [150]


def test_resolve_release_fetches_the_installed_release_and_pins_its_digest(release):
    asked = []

    def fetcher(version):
        asked.append(version)
        return release.encode()

    found = deploy_init.resolve_release(None, None, fetcher=fetcher)

    assert asked == [narwhal.__version__]
    assert found.manifest == release
    assert found.sha256 == release_manifest.sha256(release.encode())


def test_resolve_release_checks_the_signature_of_the_fetched_manifest(
    release, tmp_path, monkeypatch
):
    monkeypatch.setenv("PATH", str(tmp_path))

    with pytest.raises(release_manifest.ManifestError, match="cosign is not on PATH"):
        deploy_init.resolve_release(
            None,
            None,
            fetcher=lambda version: release.encode(),
            signed=True,
            bundle_fetcher=lambda version: b"{}",
        )


@pytest.mark.parametrize(
    ("out", "release_file", "unsigned", "command"),
    [
        ("narwhal-fleet.yaml", None, False, "narwhal deploy plan"),
        ("my fleet.yaml", None, False, "narwhal deploy plan --fleet 'my fleet.yaml'"),
        ("narwhal-fleet.yaml", "m.json", False, "narwhal deploy plan --release-manifest m.json"),
        (
            "narwhal-fleet.yaml",
            "m.json",
            True,
            "narwhal deploy plan --release-manifest m.json --skip-signature-check",
        ),
    ],
)
def test_next_plan_names_the_plan_command_for_the_written_fleet(
    out, release_file, unsigned, command
):
    found = deploy_init.next_plan(Path(out), release_file and Path(release_file), unsigned)

    assert found == command


@pytest.mark.parametrize(
    ("out", "secrets"),
    [("fleet.yaml", "fleet-secrets.yaml"), ("conf/fleet", "conf/fleet-secrets.yaml")],
)
def test_secrets_path_names_the_secrets_file_beside_the_fleet(out, secrets):
    assert deploy_init.secrets_path(Path(out)) == Path(secrets)


def test_yaml_lines_write_block_yaml_with_the_comments_of_each_path():
    node = {"a": {"b": [1, 2], "c": [{"d": 1, "e": {"f": "x"}}], "g": {}}, "h": [[1]]}
    comments = {("a",): ["about a"], ("a", "c", 0): ["first c"], ("a", "c", 0, "d"): ["about d"]}

    text = "\n".join(deploy_init.yaml_lines(node, comments))

    assert yaml.safe_load(text) == node
    assert "# about a\na:" in text
    assert "    # first c\n    # about d\n    - d: 1" in text
