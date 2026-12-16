"""Tests for the stage environment that a fleet file gives on SSH hosts."""

from __future__ import annotations

import importlib
import json

import pytest

from narwhal.deployment.spec import fleet_spec, inputs, release_manifest
from narwhal.deployment.spec.inputs import InputError

PAIR = {
    "spec.ssh.hosts.2": {"name": "node-3", "destination": "deploy@10.0.0.3", "engines": False},
    "spec.ssh.standby": {"host": "node-2", "url": "http://10.0.0.2:8000"},
    "spec.ssh.loadBalancer": {"host": "node-3", "url": "http://10.0.0.3:8080"},
}


@pytest.fixture(scope="module", autouse=True)
def kubernetes_target():
    """Kubernetes target, imported before the tests run."""
    importlib.import_module("narwhal.deployment.kubernetes.cli")


@pytest.fixture
def ssh_load(ssh_fleet, edit, write_yaml):
    """Function that loads the SSH fleet with edits and returns its environment."""

    def load(settings=(), **options):
        path = write_yaml(edit(ssh_fleet, dict(settings)))
        return fleet_spec.load(path, target="ssh", **options).env

    return load


@pytest.fixture
def refused(ssh_load):
    """Function that returns the problems of a refused fleet."""

    def problems(settings):
        with pytest.raises(InputError) as raised:
            ssh_load(settings)
        return raised.value.problems

    return problems


def test_load_places_one_engine_on_each_host_with_its_own_ports(ssh_load):
    env = ssh_load()

    assert env["NARWHAL_NODE_1_SSH"] == "deploy@10.0.0.1"
    assert env["NARWHAL_NODE_2_SSH"] == "deploy@10.0.0.2"
    assert (env["NARWHAL_NODE_1_ENGINE_PORT"], env["NARWHAL_NODE_2_ENGINE_PORT"]) == (
        "8001",
        "8002",
    )
    assert env["NARWHAL_NODE_2_UCX_TCP_PORT_RANGE"] == "20100-20199"
    assert json.loads(env["NARWHAL_SSH_HOST_NAMES"]) == {
        "deploy@10.0.0.1": "node-1",
        "deploy@10.0.0.2": "node-2",
    }


def test_load_places_two_engines_on_a_single_host(ssh_load):
    env = ssh_load({"spec.ssh.hosts": [{"name": "node-1", "destination": "deploy@10.0.0.1"}]})

    assert env["NARWHAL_NODE_1_SSH"] == env["NARWHAL_NODE_2_SSH"] == "deploy@10.0.0.1"
    assert "NARWHAL_NODE_3_SSH" not in env


def test_load_gives_the_settings_every_stage_reads_with_the_schema_defaults(ssh_load):
    env = ssh_load()

    settings = inputs.settings(env)

    assert (settings.ttft_s, settings.tpot_s) == (None, None)
    assert settings.router_url == "http://10.0.0.1:8000"
    assert settings.samples == 10
    assert env["NARWHAL_ROUTER_TOKEN"] == "r" * 64
    assert (env["NARWHAL_MODEL_DIR"], env["NARWHAL_RUN_DIR"]) == ("/models/test-model", "/srv/runs")


def test_load_carries_each_field_to_its_variable(ssh_load):
    env = ssh_load(
        {
            "spec.slo": {"ttftS": "2", "tpotS": "0.1"},
            "spec.engines.ports": {"engine": 7000},
            "spec.engines.rdma": {"gidIndex": 3, "roceMode": "v2"},
            "spec.engines.fabricInterface": "eth1",
            "spec.engines.model.file": "weights/model.gguf",
            "spec.engines.model.fileSha256": "b" * 64,
            "spec.ssh.monitoring": {
                "fleetName": "prod",
                "targetsUrl": "http://t",
                "gpuExporterPort": 9400,
            },
            "spec.ssh.jump": "bastion",
            "spec.timeouts": {"defaultSeconds": 600, "stages": {"engine-check": 60}},
            "spec.serving": {"maxConnections": 32, "prefillOnDecode": True},
            "spec.profiling.decodeConcurrency": [1, 4],
            "spec.profiling.decodeRepeats": 2,
        }
    )

    assert (env["NARWHAL_TTFT_S"], env["NARWHAL_TPOT_S"]) == ("2", "0.1")
    assert env["NARWHAL_ENGINE_PORT"] == "7000"
    assert "NARWHAL_NODE_1_ENGINE_PORT" not in env
    assert env["NARWHAL_NODE_1_ATTEST_PORT"] == "9001"
    assert (env["NARWHAL_RDMA_GID_INDEX"], env["NARWHAL_RDMA_ROCE_MODE"]) == ("3", "v2")
    assert env["NARWHAL_FABRIC_INTERFACE"] == "eth1"
    assert env["NARWHAL_MODEL_PATH"] == "/models/test-model/weights/model.gguf"
    assert (env["NARWHAL_FLEET_NAME"], env["NARWHAL_TARGETS_URL"]) == ("prod", "http://t")
    assert env["NARWHAL_GPU_EXPORTER_PORT"] == "9400"
    assert env["NARWHAL_SSH_JUMP"] == "bastion"
    assert env["NARWHAL_STAGE_TIMEOUT_SECONDS"] == "600"
    assert env["NARWHAL_STAGE_ENGINE_CHECK_TIMEOUT_SECONDS"] == "60"
    assert json.loads(env["NARWHAL_FLEET_SETTINGS"]) == {
        "serving": {"max_connections": 32, "prefill_on_decode": True}
    }
    assert env["NARWHAL_PROFILE_PREFILL_ON_DECODE"] == "true"
    assert env["NARWHAL_PROFILE_DECODE_CONCURRENCY"] == "1,4"
    assert env["NARWHAL_PROFILE_DECODE_REPEATS"] == "2"


def test_load_takes_each_engine_its_own_settings_from_spec_ssh_engines(ssh_load):
    env = ssh_load(
        {
            "spec.engines.model.file": "model.gguf",
            "spec.engines.model.fileSha256": "b" * 64,
            "spec.engines.nodes": [
                {"node": "node-1", "ports": {"engine": 7001}, "rdma": {"gidIndex": 1}},
                {"node": "node-2", "fabricInterface": "ib0"},
            ],
            "spec.ssh.modelDir": None,
            "spec.ssh.engines": [
                {"engine": 1, "modelDir": "/a", "address": "10.1.0.1"},
                {"engine": 2, "modelDir": "/b", "url": "http://e2:8000"},
            ],
        }
    )

    assert env["NARWHAL_NODE_1_ENGINE_PORT"] == "7001"
    assert env["NARWHAL_NODE_1_RDMA_GID_INDEX"] == "1"
    assert env["NARWHAL_NODE_2_FABRIC_INTERFACE"] == "ib0"
    assert (env["NARWHAL_NODE_1_MODEL_DIR"], env["NARWHAL_NODE_2_MODEL_DIR"]) == ("/a", "/b")
    assert env["NARWHAL_NODE_2_MODEL_PATH"] == "/b/model.gguf"
    assert (env["NARWHAL_NODE_1_IP"], env["NARWHAL_NODE_2_URL"]) == ("10.1.0.1", "http://e2:8000")
    assert "NARWHAL_MODEL_PATH" not in env


def test_load_sets_the_launch_entries_of_the_fleet(ssh_load):
    env = ssh_load(
        {
            "spec.engines.launch": [
                {"name": "NARWHAL_ENGINE_BACKEND", "value": "sglang"},
                {"name": "NARWHAL_NODE_2_GPU_IDS", "value": "2,3"},
            ]
        }
    )

    assert (env["NARWHAL_ENGINE_BACKEND"], env["NARWHAL_NODE_2_GPU_IDS"]) == ("sglang", "2,3")


@pytest.mark.parametrize(
    ("name", "owner"),
    [
        ("NARWHAL_ENGINE_PORT", "spec.engines.ports.engine"),
        ("NARWHAL_SSH_PASSWORD", "names a credential"),
        ("NARWHAL_MEDIA_DOMAINS", "spec.serving.mediaDomains"),
        ("NARWHAL_ROUTER_URL", "spec.ssh.router.url"),
        ("NARWHAL_PROFILE_PREFILL_LENS", "spec.profiling.prefillLens"),
        ("NARWHAL_WITNESS_SSH", "witnessHost (which no stage reads as a launch input)"),
        ("NARWHAL_ALERTMANAGER_URL", "alertmanagerUrl (monitoring)"),
        ("NARWHAL_GPU_EXPORTER_PORT", "spec.ssh.monitoring.gpuExporterPort"),
    ],
)
def test_load_refuses_a_launch_entry_that_another_field_sets(refused, name, owner):
    [problem] = refused({"spec.engines.launch": [{"name": name, "value": "1"}]})

    assert problem.startswith(f"spec.engines.launch entry {name} is set by ")
    assert owner in problem


def test_load_puts_the_model_token_outside_every_narwhal_variable(ssh_load, write_secrets):
    secrets = write_secrets({"routerToken": "r", "modelToken": "hf_secret"}, name="model.yaml")

    env = ssh_load(
        {
            "spec.ssh.secretsFile": str(secrets),
            "spec.engines.model.fetch": {"source": "hf://org/model", "revision": "0" * 40},
        }
    )

    assert env["NARWHAL_MODEL_SOURCE"] == "hf://org/model"
    assert env["NARWHAL_MODEL_SOURCE_TOKEN_ENV"] == fleet_spec.MODEL_TOKEN_VARIABLE
    assert env[fleet_spec.MODEL_TOKEN_VARIABLE] == "hf_secret"
    assert [name for name, value in env.items() if value == "hf_secret"] == [
        fleet_spec.MODEL_TOKEN_VARIABLE
    ]


def test_load_gives_each_host_password_to_the_role_that_uses_the_host(ssh_load, write_secrets):
    secrets = write_secrets(
        {"routerToken": "r", "engineKey": "k", "sshPasswords": {"node-2": "pw"}}, name="pw.yaml"
    )

    env = ssh_load({"spec.ssh.secretsFile": str(secrets)})

    assert env["NARWHAL_NODE_2_SSH_PASSWORD"] == "pw"
    assert env["NARWHAL_ENGINE_KEY"] == "k"


def test_load_refuses_a_password_for_a_host_the_fleet_does_not_list(refused, write_secrets):
    secrets = write_secrets({"sshPasswords": {"node-9": "pw"}}, name="pw.yaml")

    [problem] = refused({"spec.ssh.secretsFile": str(secrets)})

    assert "sshPasswords.node-9" in problem


def test_load_derives_the_witness_url_of_a_router_pair_from_the_load_balancer(ssh_load):
    env = ssh_load(PAIR)

    assert env["NARWHAL_STANDBY_ROUTER_SSH"] == "deploy@10.0.0.2"
    assert env["NARWHAL_LOAD_BALANCER_SSH"] == "deploy@10.0.0.3"
    assert env["NARWHAL_LOAD_BALANCER_URL"] == "http://10.0.0.3:8080"
    assert env["NARWHAL_WITNESS_URL"] == "http://10.0.0.3:8470"
    assert env["NARWHAL_HAPROXY_IMAGE"] == release_manifest.HAPROXY_IMAGE


@pytest.mark.parametrize(
    ("destination", "url"),
    [
        ("deploy@witness.example", "http://witness.example:8470"),
        ("ssh://deploy@[2001:db8::3]:22", "http://[2001:db8::3]:8470"),
    ],
)
def test_load_derives_the_witness_url_from_the_destination_of_its_host(ssh_load, destination, url):
    env = ssh_load(
        {
            **PAIR,
            "spec.ssh.hosts.2.destination": destination,
            "spec.ssh.loadBalancer.url": "http://10.0.0.9:8080",
            "spec.ssh.lease.witnessHost": "node-3",
            "spec.ssh.loadBalancer.host": "node-1",
        }
    )

    assert env["NARWHAL_WITNESS_SSH"] == destination
    assert env["NARWHAL_WITNESS_URL"] == url


def test_load_takes_the_witness_url_from_a_router_url_on_the_witness_host(ssh_load):
    env = ssh_load(
        {
            **PAIR,
            "spec.ssh.standby.url": "http://[2001:db8::2]:8000",
            "spec.ssh.lease.witnessHost": "node-2",
        }
    )

    assert env["NARWHAL_WITNESS_URL"] == "http://[2001:db8::2]:8470"


@pytest.mark.parametrize(
    ("settings", "field"),
    [
        (
            {
                **PAIR,
                "spec.ssh.hosts.2.destination": "deploy@2001:db8::3",
                "spec.ssh.loadBalancer.host": "node-1",
                "spec.ssh.lease.witnessHost": "node-3",
            },
            "spec.ssh.hosts[node-3].destination",
        ),
        ({"spec.ssh.lease.witnessHost": "node-2"}, "spec.ssh.lease.witnessHost needs"),
        (
            {"spec.ssh.hosts.0.engines": False, "spec.ssh.hosts.1.engines": False},
            "every host sets engines: false",
        ),
        (
            {
                "spec.ssh.hosts.1.engines": False,
                "spec.engines.nodes": [{"node": "node-1"}, {"node": "node-2"}],
            },
            "spec.engines.nodes[1].node: node-2 sets engines: false",
        ),
        ({"spec.ssh.hosts.1.destination": "deploy@10.0.0.1"}, "another host has destination"),
        (
            {"spec.engines.nodes": [{"node": "gpu-1"}, {"node": "gpu-1"}, {"node": "node-2"}]},
            "spec.engines.nodes[0..1].node: gpu-1 is no host of spec.ssh.hosts",
        ),
        ({"spec.ssh.router.host": "node-9"}, "spec.ssh.router.host: node-9 is no host"),
        (
            {"spec.ssh.hosts.2": {**PAIR["spec.ssh.hosts.2"]}},
            "no engine, router, load balancer or witness runs on node-3",
        ),
        ({"spec.ssh.engines": [{"engine": 3, "runDir": "/r"}]}, "spec.ssh.engines[engine=3]"),
        ({"spec.ssh.runDir": None}, "set spec.ssh.runDir, or runDir of engine 1"),
        (
            {
                "spec.engines.gpusPerEngine": 2,
                "spec.engines.nodes": [{"node": "node-1"}, {"node": "node-2"}],
                "spec.engines.launch": [{"name": "NARWHAL_NODE_1_GPU_IDS", "value": "0"}],
            },
            "names 1 GPU and spec.engines.gpusPerEngine is 2",
        ),
    ],
    ids=[
        "witness-ipv6-unbracketed",
        "witness-without-pair",
        "no-engine-host",
        "node-without-engines",
        "duplicate-destination",
        "unknown-node-hosts",
        "unknown-router-host",
        "unused-host",
        "engine-out-of-range",
        "no-run-dir",
        "gpu-ids-count",
    ],
)
def test_load_names_each_field_the_ssh_target_refuses(refused, settings, field):
    problems = refused(settings)

    assert any(field in problem for problem in problems), problems


def test_load_names_the_secret_a_control_character_reaches(refused, write_secrets):
    secrets = write_secrets({"routerToken": "r\x01"}, name="control.yaml")

    [problem] = refused({"spec.ssh.secretsFile": str(secrets)})

    assert problem.startswith("a control character reaches routerToken in the secrets file")


def test_load_checks_the_release_manifest_the_fleet_pins(ssh_load, manifest_file, release):
    loaded = ssh_load(release_file=manifest_file, manifest=True)

    assert loaded["NARWHAL_RELEASE_VERSION"] == release.version


def test_load_refuses_an_haproxy_image_the_release_does_not_pin(
    ssh_fleet, edit, write_yaml, manifest_file
):
    path = write_yaml(edit(ssh_fleet, {**PAIR, "spec.images.haproxy": "sha256:" + "c" * 64}))

    with pytest.raises(InputError, match=r"spec\.images\.haproxy is sha256:c+, but release"):
        fleet_spec.load(path, target="ssh", manifest=True, release_file=manifest_file)


def test_load_names_spec_release_when_the_manifest_differs_from_its_pin(
    ssh_fleet, edit, write_yaml, manifest_file
):
    path = write_yaml(edit(ssh_fleet, {"spec.release.manifestSha256": "0" * 64}))

    with pytest.raises(InputError, match=r"^spec\.release: the release manifest's SHA-256"):
        fleet_spec.load(path, target="ssh", manifest=True, release_file=manifest_file)


def test_load_refuses_a_fleet_whose_document_is_wrong_before_it_reads_secrets(
    ssh_fleet, edit, write_yaml
):
    path = write_yaml(edit(ssh_fleet, {"kind": "Fleet", "spec.ssh.secretsFile": "/missing"}))

    with pytest.raises(InputError) as raised:
        fleet_spec.load(path, target="ssh")

    assert raised.value.problems == ("set kind to NarwhalFleet",)


def test_load_for_kubernetes_gives_the_variables_the_controller_reads(kubernetes_fleet, write_yaml):
    loaded = fleet_spec.load(
        write_yaml(kubernetes_fleet),
        target="kubernetes",
        environ={"NARWHAL_KUBERNETES_CONTEXT": "kind", "NARWHAL_TTFT_S": "9"},
    )

    assert loaded.env["NARWHAL_KUBERNETES_NAMESPACE"] == "inference"
    assert loaded.env["NARWHAL_ENGINE_MODEL_NAME"] == "test-model"
    assert "NARWHAL_TTFT_S" not in loaded.env


def test_workstation_keeps_the_settings_of_the_workstation_alone():
    environ = {
        "HOME": "/home/u",
        "NARWHAL_KUBECTL": "kubectl",
        "NARWHAL_TTFT_S": "2",
    }

    assert fleet_spec.workstation(environ) == {
        "HOME": "/home/u",
        "NARWHAL_KUBECTL": "kubectl",
    }


def test_generated_names_the_files_discover_writes_under_the_config_directory(tmp_path):
    assert fleet_spec.generated(tmp_path) == {
        "NARWHAL_HOSTS": str(tmp_path / "hosts.local.json"),
        "NARWHAL_FLEET": str(tmp_path / "fleet.json"),
        "NARWHAL_LAUNCH_CONFIG": str(tmp_path / "engine-launch.local.json"),
    }


def test_load_reads_the_tls_listener_of_the_load_balancer(ssh_load):
    balancer = {
        **PAIR["spec.ssh.loadBalancer"],
        "tls": {
            "url": "https://lb.example:8443",
            "bind": "0.0.0.0:8443",
            "certificate": "/etc/narwhal/tls.pem",
        },
    }

    env = ssh_load({**PAIR, "spec.ssh.loadBalancer": balancer})

    assert env["NARWHAL_LOAD_BALANCER_TLS_URL"] == "https://lb.example:8443"
    assert env["NARWHAL_LOAD_BALANCER_TLS_BIND"] == "0.0.0.0:8443"
    assert env["NARWHAL_LOAD_BALANCER_TLS_CERTIFICATE"] == "/etc/narwhal/tls.pem"
