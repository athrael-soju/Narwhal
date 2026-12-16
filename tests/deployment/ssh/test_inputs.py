"""Tests for the inputs of an SSH deployment and its router pair settings."""

from __future__ import annotations

import pytest

from narwhal.deployment.provision.discovery import derive_hosts
from narwhal.deployment.spec import router_settings
from narwhal.deployment.spec.inputs import InputError
from narwhal.deployment.ssh.inputs import (
    SINGLE_ROUTER,
    inputs,
    model_inputs,
    pair,
    placed,
    survival,
)

INPUT_NAMES = {
    "access",
    "destinations",
    "router_hosts",
    "discovery",
    "model",
    "release",
    "profile_method",
    "calibration_method",
    "container_mounts",
    "slo",
    "deadline_margin",
    "profiling",
    "calibration",
    "fabric_workload",
    "fabric_test",
    "router",
    "monitoring",
    "role_settings",
    "trial",
}


def test_inputs_digest_every_input_of_a_valid_fleet(env):
    found = inputs(env)

    assert set(found) == INPUT_NAMES
    assert all(value.digest.startswith("sha256:") for value in found.values())
    assert found["trial"].source == "no --trial"


def test_the_access_digest_follows_the_known_hosts_file(env, known_hosts):
    before = inputs(env)["access"].digest

    known_hosts.write_text("host-b ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIB\n")

    assert inputs(env)["access"].digest != before


@pytest.mark.parametrize(("on", "facts"), [(True, {"slo", "profiling"}), (False, {"slo"})])
def test_prefill_on_decode_changes_profiling_digest(env, on, facts):
    before = inputs(env)

    after = inputs({**env, **router_settings.env({"serving": {"prefillOnDecode": on}})})

    assert {name for name in after if after[name].digest != before[name].digest} == facts


@pytest.mark.parametrize("port", ["1", "65535"], ids=["lowest", "highest"])
def test_the_gpu_exporter_port_changes_the_monitoring_digest(env, port):
    before = inputs(env)

    after = inputs({**env, "NARWHAL_GPU_EXPORTER_PORT": port})

    assert {name for name in after if after[name].digest != before[name].digest} == {"monitoring"}


def test_a_stage_time_limit_changes_no_input_digest(env):
    before = inputs(env)

    after = inputs({**env, "NARWHAL_STAGE_ACCESS_TIMEOUT_SECONDS": "90"})

    assert after == before


@pytest.mark.parametrize(
    ("settings", "named"),
    [
        ({"NARWHAL_ROUTER_TOKEN": None}, "NARWHAL_ROUTER_TOKEN"),
        ({"NARWHAL_ROUTER_TOKEN": "b" * 64}, "NARWHAL_ROUTER_TOKEN equals"),
        ({"NARWHAL_ENGINE_KEY": "short"}, "NARWHAL_ENGINE_KEY must hold"),
        ({"NARWHAL_ATTESTATION_KEY": "short"}, "NARWHAL_ATTESTATION_KEY must hold"),
        ({"NARWHAL_ATTESTATION_KEY": "b" * 64}, "NARWHAL_ATTESTATION_KEY equals"),
        ({"NARWHAL_SSH_KNOWN_HOSTS": "/nonexistent/known_hosts"}, "NARWHAL_SSH_KNOWN_HOSTS"),
        ({"NARWHAL_NODE_1_SSH": "-oProxyCommand=x"}, "NARWHAL_NODE_1_SSH"),
        ({"NARWHAL_ENGINE_IMAGE": "ghcr.io/example/engine:latest"}, "engine-1: pin"),
        ({"NARWHAL_MODEL_DIR": None}, "engine-1: set NARWHAL_MODEL_DIR"),
        ({"NARWHAL_MODEL_DIR": "srv/models"}, "engine-1: NARWHAL_MODEL_DIR 'srv/models'"),
        (
            {"NARWHAL_MODEL_SOURCE": "host:/srv/model", "NARWHAL_MODEL_DIR": "/models/"},
            "engine-1: NARWHAL_MODEL_DIR '/models/' must be at least two levels below /",
        ),
        ({"NARWHAL_NODE_2_RUN_DIR": "/runs:x"}, "engine-2: NARWHAL_NODE_2_RUN_DIR"),
        ({"NARWHAL_MODEL_TREE_SHA256": "abc"}, "NARWHAL_MODEL_TREE_SHA256"),
        ({"NARWHAL_NODE_1_URL": "http://192.0.2.10:8001/v1"}, "NARWHAL_NODE_1_URL"),
        ({"NARWHAL_NODE_1_ATTESTATION_URL": "http://h:1/x"}, "NARWHAL_NODE_1_ATTESTATION_URL"),
        ({"NARWHAL_NODE_2_IP": "[2001:db8::1]"}, "NARWHAL_NODE_2_IP"),
        ({"NARWHAL_NODE_1_UCX_TCP_PORT_RANGE": "20100-20000"}, "NARWHAL_NODE_1_UCX_TCP"),
        (
            {"NARWHAL_NODE_1_UCX_TCP_PORT_RANGE": None, "NARWHAL_UCX_TCP_PORT_RANGE": "1-70000"},
            "engine-1: NARWHAL_UCX_TCP_PORT_RANGE",
        ),
        ({"NARWHAL_ENGINE_BACKEND": "no-such-backend"}, "NARWHAL_ENGINE_BACKEND"),
        (
            {"NARWHAL_ENGINE_BACKEND": "sglang", "NARWHAL_ENGINE_KEY": None},
            "NARWHAL_ENGINE_KEY: SGLang",
        ),
        ({"NARWHAL_ENGINE_MODEL_NAME": None}, "NARWHAL_ENGINE_MODEL_NAME"),
        ({"NARWHAL_FLEET_NAME": "First Fleet"}, "NARWHAL_FLEET_NAME"),
        ({"NARWHAL_ALERTMANAGER_URL": "ftp://am"}, "NARWHAL_ALERTMANAGER_URL"),
        ({"NARWHAL_GRAFANA_BIND_ADDRESS": "host:3000"}, "NARWHAL_GRAFANA_BIND_ADDRESS"),
        ({"NARWHAL_PROMETHEUS_LISTEN_ADDRESS": "nowhere"}, "NARWHAL_PROMETHEUS_LISTEN_ADDRESS"),
        ({"NARWHAL_TARGETS_URL": "https://t:1"}, "NARWHAL_TARGETS_URL"),
        ({"NARWHAL_GPU_EXPORTER_PORT": "65536"}, "NARWHAL_GPU_EXPORTER_PORT"),
        ({"NARWHAL_GPU_EXPORTER_PORT": "0"}, "NARWHAL_GPU_EXPORTER_PORT"),
        ({"NARWHAL_GPU_EXPORTER_PORT": "dcgm"}, "NARWHAL_GPU_EXPORTER_PORT"),
        ({"NARWHAL_GPU_EXPORTER_PORT": "94\u00b2"}, "NARWHAL_GPU_EXPORTER_PORT"),
        ({"NARWHAL_ROUTER_URL": "http://192.0.2.10"}, "NARWHAL_ROUTER_URL"),
        ({"NARWHAL_FABRIC_PROMPT_TOKENS": "many"}, "NARWHAL_FABRIC_PROMPT_TOKENS"),
        ({"NARWHAL_GPUS_PER_ENGINE": "0"}, "spec.engines.gpusPerEngine must be a whole number"),
        ({"NARWHAL_STAGE_ROUTER_START_TIMEOUT_SECONDS": "20"}, "spec.serving.gracefulTimeoutS"),
        (
            {"NARWHAL_MODEL_SOURCE": "/srv/source", "NARWHAL_NODE_2_MODEL_TREE_SHA256": "e" * 64},
            "NARWHAL_MODEL_TREE_SHA256 for every engine",
        ),
    ],
    ids=lambda value: (
        "-".join(f"{k}={v}" for k, v in value.items())[:60] if isinstance(value, dict) else None
    ),
)
def test_inputs_refuse_a_missing_or_malformed_input_by_name(env, settings, named):
    for name, value in settings.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value

    with pytest.raises(InputError, match=named):
        inputs(env)


@pytest.mark.parametrize(
    ("settings", "named"),
    [
        (
            {"NARWHAL_NODE_1_GPU_IDS": "0,1", "NARWHAL_NODE_2_GPU_IDS": "0,1,2,3"},
            "engine-1 has 2 GPUs at tensor-parallel size 2, and engine-2 has 4 GPUs at "
            "tensor-parallel size 4: Narwhal deploys engines of one size",
        ),
        (
            {
                "NARWHAL_TENSOR_PARALLEL_SIZE": "2",
                "NARWHAL_NODE_1_GPU_IDS": "0,1",
                "NARWHAL_NODE_2_GPU_IDS": "0,1,2,3",
            },
            "engine-1 has 2 GPUs at tensor-parallel size 2, and engine-2 has 4 GPUs at "
            "tensor-parallel size 2",
        ),
        (
            {"NARWHAL_TENSOR_PARALLEL_SIZE": "2", "NARWHAL_NODE_2_TENSOR_PARALLEL_SIZE": "4"},
            "engine-1 has tensor-parallel size 2, and engine-2 has tensor-parallel size 4",
        ),
        (
            {"NARWHAL_GPUS_PER_ENGINE": "2", "NARWHAL_NODE_1_TENSOR_PARALLEL_SIZE": "1"},
            "engine-1 has 2 GPUs at tensor-parallel size 1, and engine-2 has 2 GPUs at "
            "tensor-parallel size 2",
        ),
    ],
    ids=["gpus", "gpus-at-one-size", "sizes", "size-of-shared-gpus"],
)
def test_inputs_refuse_engines_of_different_sizes(env, settings, named):
    with pytest.raises(InputError, match=named):
        inputs(env | settings)


@pytest.mark.parametrize(
    "settings",
    [
        {"NARWHAL_NODE_1_GPU_IDS": "0,1", "NARWHAL_NODE_2_GPU_IDS": "2,3"},
        {"NARWHAL_NODE_1_GPU_IDS": "0,1"},
        {"NARWHAL_GPUS_PER_ENGINE": "2", "NARWHAL_TENSOR_PARALLEL_SIZE": "2"},
    ],
    ids=["same-gpus", "one-engine-named", "shared"],
)
def test_inputs_accept_engines_of_one_size_or_unknown_size(env, settings):
    inputs(env | settings)


def test_inputs_name_every_problem_at_once(env):
    env.pop("NARWHAL_ENGINE_MODEL_NAME")
    env["NARWHAL_FLEET_NAME"] = "First Fleet"

    with pytest.raises(InputError) as raised:
        inputs(env)

    assert any("NARWHAL_ENGINE_MODEL_NAME" in p for p in raised.value.problems)
    assert any("NARWHAL_FLEET_NAME" in p for p in raised.value.problems)


def test_a_trial_needs_prefix_caching_off_on_every_engine(env, trial_file):
    with pytest.raises(InputError) as raised:
        inputs(env, trial_file())

    assert [p.split(":")[0] for p in raised.value.problems] == ["engine-1", "engine-2"]
    assert all("PREFIX_CACHING" in p for p in raised.value.problems)


def test_a_trial_input_is_the_digest_of_the_file_read(env, trial_file):
    snapshot = trial_file()

    found = inputs({**env, "NARWHAL_PREFIX_CACHING": "false"}, snapshot)

    assert found["trial"].digest == "sha256:" + snapshot.digest
    assert found["trial"].source == str(snapshot.path)


def test_inputs_refuse_an_invalid_trial_definition(env, trial_file):
    with pytest.raises(InputError, match="rates_rps"):
        inputs({**env, "NARWHAL_PREFIX_CACHING": "false"}, trial_file(rates_rps=[2, 1]))


def test_a_valid_router_pair_is_read_with_its_trailing_slashes_dropped(paired_env):
    paired_env["NARWHAL_STANDBY_ROUTER_URL"] += "/"

    found = pair(paired_env)

    assert found.standby_url == "http://192.0.2.12:8000"
    assert found.balancer_url == "http://192.0.2.10:8080"
    assert found.balancer_bind == "192.0.2.10:8080"
    assert found.witness_url == "http://192.0.2.10:8090"


@pytest.mark.parametrize(
    ("settings", "named"),
    [
        ({"NARWHAL_STANDBY_ROUTER_URL": None}, "NARWHAL_STANDBY_ROUTER_URL"),
        ({"NARWHAL_STANDBY_ROUTER_URL": "http://127.0.0.1:8000"}, "not a loopback"),
        ({"NARWHAL_ROUTER_URL": "http://0.0.0.0:8000"}, "NARWHAL_ROUTER_URL .*wildcard"),
        ({"NARWHAL_STANDBY_ROUTER_URL": "http://192.0.2.10:8000"}, "another origin"),
        ({"NARWHAL_LOAD_BALANCER_URL": "http://192.0.2.10:8080/lb"}, "NARWHAL_LOAD_BALANCER_URL"),
        ({"NARWHAL_WITNESS_URL": None}, "witnessHost"),
        ({"NARWHAL_WITNESS_URL": "http://localhost:8090"}, "loopback address"),
        ({"NARWHAL_WITNESS_URL": "http://[::]:8090"}, "wildcard"),
        ({"NARWHAL_HAPROXY_IMAGE": "haproxy:3"}, "NARWHAL_HAPROXY_IMAGE"),
    ],
    ids=[
        "no-standby",
        "loopback-standby",
        "wildcard-primary",
        "same-origin",
        "balancer-path",
        "no-witness",
        "loopback-witness",
        "wildcard-witness",
        "unpinned-haproxy",
    ],
)
def test_pair_refuses_a_router_pair_setting_by_name(paired_env, settings, named):
    for name, value in settings.items():
        if value is None:
            paired_env.pop(name)
        else:
            paired_env[name] = value

    with pytest.raises(InputError, match=named):
        pair(paired_env)


def test_inputs_check_the_router_pair_of_a_paired_fleet(paired_env):
    paired_env["NARWHAL_HAPROXY_IMAGE"] = "haproxy:3"

    with pytest.raises(InputError, match="NARWHAL_HAPROXY_IMAGE"):
        inputs(paired_env)


def test_a_single_router_survives_no_host_loss(env):
    assert survival(env) == SINGLE_ROUTER


def test_a_pair_sharing_the_router_host_says_what_to_move_to_a_third_host(paired_env):
    paired_env["NARWHAL_WITNESS_SSH"] = "deploy@host-a"

    text = survival(paired_env)

    assert "loss of node-3 (standby router)" in text
    assert "stops when node-1 (primary router, load balancer, witness) is lost" in text
    assert "spec.ssh.loadBalancer.host and spec.ssh.lease.witnessHost" in text


def test_a_pair_with_its_balancer_and_witness_elsewhere_survives_either_router_host(paired_env):
    paired_env["NARWHAL_LOAD_BALANCER_SSH"] = "deploy@host-b"
    paired_env["NARWHAL_NODE_3_SSH"] = "deploy@host-c"

    text = survival(paired_env)

    assert "loss of node-1 (primary router) or node-3 (standby router)." in text
    assert "fewer than" not in text
    assert "Put" not in text


def test_a_pair_names_the_hosts_whose_loss_leaves_too_few_engines(paired_env):
    paired_env["NARWHAL_LOAD_BALANCER_SSH"] = "deploy@host-c"
    paired_env["NARWHAL_STANDBY_ROUTER_SSH"] = "deploy@host-b"

    text = survival(paired_env)

    assert "keeps serving through the loss of no single host." in text
    assert (
        "The loss of node-1 (primary router) or node-2 (standby router) leaves fewer than 2 "
        "engines. It stops when node-3 (load balancer, witness) is lost"
    ) in text


def test_placed_splits_each_hosts_engine_roles_from_its_other_roles(paired_env):
    hosts = derive_hosts(paired_env)

    engines = placed(paired_env, hosts, engines=True)
    others = placed(paired_env, hosts, engines=False)

    assert engines == {
        "node-1": {"ssh": "deploy@host-a", "roles": ["engine-1"]},
        "node-2": {"ssh": "deploy@host-b", "roles": ["engine-2"]},
    }
    assert others == {
        "node-1": {"ssh": "deploy@host-a", "roles": ["router", "load-balancer", "witness"]},
        "node-3": {"ssh": "deploy@host-c", "roles": ["standby-router"]},
    }


def test_the_model_input_is_none_without_a_model_source(env):
    assert model_inputs(env, derive_hosts(env)) is None


def test_the_model_input_holds_each_engines_tree_and_directory(env):
    env["NARWHAL_MODEL_SOURCE"] = "/srv/source"

    found = model_inputs(env, derive_hosts(env))

    assert found["NARWHAL_MODEL_SOURCE"] == "/srv/source"
    assert found["engines"]["engine-2"] == {"tree": "c" * 64, "dir": "/srv/models/served-model"}


TLS = {
    "NARWHAL_LOAD_BALANCER_TLS_URL": "https://192.0.2.10:8443/",
    "NARWHAL_LOAD_BALANCER_TLS_CERTIFICATE": "/etc/narwhal/tls.pem",
}


def test_a_router_pair_reads_the_tls_listener_of_its_load_balancer(paired_env):
    found = pair({**paired_env, **TLS})

    assert found.balancer_tls_url == "https://192.0.2.10:8443"
    assert found.balancer_tls_bind == "192.0.2.10:8443"
    assert found.balancer_tls_certificate == "/etc/narwhal/tls.pem"
    assert found.balancer_tls_connect == ""
    assert pair(paired_env).balancer_tls_bind == ""


@pytest.mark.parametrize(
    ("bind", "connect"),
    [
        ("0.0.0.0:8443", "127.0.0.1:8443"),
        ("[::]:8443", "[::1]:8443"),
        ("10.0.0.5:9443", "10.0.0.5:9443"),
    ],
    ids=["wildcard", "ipv6-wildcard", "address"],
)
def test_a_tls_bind_address_sets_the_listener_and_the_ready_check_address(
    paired_env, bind, connect
):
    tls = {**TLS, "NARWHAL_LOAD_BALANCER_TLS_URL": "https://lb.example:8443"}

    found = pair({**paired_env, **tls, "NARWHAL_LOAD_BALANCER_TLS_BIND": bind})

    assert (found.balancer_tls_url, found.balancer_tls_bind) == ("https://lb.example:8443", bind)
    assert found.balancer_tls_connect == connect


@pytest.mark.parametrize(
    ("settings", "named"),
    [
        ({"NARWHAL_LOAD_BALANCER_TLS_URL": "http://192.0.2.10:8443"}, "https://HOST:PORT"),
        ({"NARWHAL_LOAD_BALANCER_TLS_URL": None}, "NARWHAL_LOAD_BALANCER_TLS_URL"),
        ({"NARWHAL_LOAD_BALANCER_TLS_CERTIFICATE": None}, "TLS_CERTIFICATE"),
        ({"NARWHAL_LOAD_BALANCER_TLS_CERTIFICATE": "tls.pem"}, "absolute path"),
        ({"NARWHAL_LOAD_BALANCER_TLS_URL": "https://192.0.2.10:8080"}, "another port"),
        ({"NARWHAL_LOAD_BALANCER_TLS_URL": "https://0.0.0.0:8443"}, "not the wildcard"),
        ({"NARWHAL_LOAD_BALANCER_TLS_CERTIFICATE": "/etc/a:b.pem"}, "without a colon"),
        ({"NARWHAL_LOAD_BALANCER_TLS_BIND": "192.0.2.10:8080"}, "another port"),
        ({"NARWHAL_LOAD_BALANCER_TLS_BIND": "0.0.0.0"}, "TLS_BIND to the HOST:PORT"),
        ({"NARWHAL_LOAD_BALANCER_TLS_BIND": "https://0.0.0.0:8443"}, "TLS_BIND to the HOST:PORT"),
    ],
    ids=[
        "plain-scheme",
        "no-url",
        "no-certificate",
        "relative-certificate",
        "same-port",
        "wildcard",
        "colon-path",
        "bind-on-the-http-port",
        "bind-without-port",
        "bind-url",
    ],
)
def test_pair_refuses_a_tls_listener_setting_by_name(paired_env, settings, named):
    env = {**paired_env, **TLS, **{k: v for k, v in settings.items() if v is not None}}
    for name, value in settings.items():
        if value is None:
            env.pop(name)

    with pytest.raises(InputError, match=named):
        pair(env)
