"""Tests for the measurement settings, the input facts and the role environments."""

from __future__ import annotations

import stat

import pytest

from narwhal.deployment.spec import inputs, role_env
from narwhal.deployment.spec.inputs import InputError

SETTINGS = {
    "NARWHAL_TTFT_S": "2",
    "NARWHAL_TPOT_S": "0.1",
    "NARWHAL_ROUTER_OVERHEAD_S": "0.05",
    "NARWHAL_FIRST_TOKEN_MARGIN_S": "0.1",
    "NARWHAL_PROFILE_PREFILL_LENS": "1024,2048",
    "NARWHAL_PROFILE_DECODE_INPUT_LENS": "512",
    "NARWHAL_PROFILE_WARMUP_REQUESTS": "2",
    "NARWHAL_CALIBRATION_INPUT_TOKENS": "256,1024",
    "NARWHAL_CALIBRATION_SAMPLES": "100",
    "NARWHAL_CALIBRATION_OBSERVATION_TIMEOUT_S": "20",
    "NARWHAL_ROUTER_URL": "http://10.0.0.1:8000/",
}


def test_settings_reads_each_value_the_stages_use():
    found = inputs.settings(SETTINGS)

    assert (found.ttft_s, found.tpot_s, found.router_overhead_s) == (2.0, 0.1, 0.05)
    assert (found.prefill_lens, found.decode_concurrency) == ("1024,2048", "")
    assert (found.warmup_requests, found.samples) == (2, 100)
    assert found.decode_repeats is None
    assert inputs.settings({**SETTINGS, "NARWHAL_PROFILE_DECODE_REPEATS": "2"}).decode_repeats == 2
    assert found.router_url == "http://10.0.0.1:8000"


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"NARWHAL_TPOT_S": ""}, "set both NARWHAL_TTFT_S and NARWHAL_TPOT_S"),
        ({"NARWHAL_TTFT_S": "0"}, "set NARWHAL_TTFT_S to a positive number"),
        ({"NARWHAL_ROUTER_OVERHEAD_S": "nan"}, "NARWHAL_ROUTER_OVERHEAD_S to a finite number"),
        ({"NARWHAL_FIRST_TOKEN_MARGIN_S": "-1"}, "NARWHAL_FIRST_TOKEN_MARGIN_S to a finite"),
        ({"NARWHAL_PROFILE_PREFILL_LENS": ""}, "NARWHAL_PROFILE_PREFILL_LENS to comma-separated"),
        ({"NARWHAL_PROFILE_DECODE_CONCURRENCY": "0,4"}, "NARWHAL_PROFILE_DECODE_CONCURRENCY"),
        ({"NARWHAL_CALIBRATION_SAMPLES": "9"}, "NARWHAL_CALIBRATION_SAMPLES to an integer of"),
        ({"NARWHAL_PROFILE_WARMUP_REQUESTS": "x"}, "NARWHAL_PROFILE_WARMUP_REQUESTS"),
        ({"NARWHAL_PROFILE_DECODE_REPEATS": "0"}, "NARWHAL_PROFILE_DECODE_REPEATS to an integer"),
        ({"NARWHAL_ROUTER_URL": "https://r:8000"}, "NARWHAL_ROUTER_URL"),
        ({"NARWHAL_ROUTER_URL": "http://r"}, "NARWHAL_ROUTER_URL"),
        ({"NARWHAL_ROUTER_URL": "http://r:99999"}, "NARWHAL_ROUTER_URL"),
        ({"NARWHAL_ROUTER_URL": "http://r:8000/v1"}, "NARWHAL_ROUTER_URL"),
    ],
    ids=[
        "one-target",
        "zero-target",
        "nan",
        "negative",
        "no-lengths",
        "zero-length",
        "few-samples",
        "warmup",
        "decode-repeats",
        "https",
        "no-port",
        "bad-port",
        "path",
    ],
)
def test_settings_names_each_value_it_refuses(changes, named):
    with pytest.raises(InputError) as raised:
        inputs.settings({**SETTINGS, **changes})

    assert any(named in problem for problem in raised.value.problems), raised.value.problems


def test_settings_reports_every_problem_at_once():
    with pytest.raises(InputError) as raised:
        inputs.settings({})

    assert len(raised.value.problems) >= 6
    assert str(raised.value) == "; ".join(raised.value.problems)


@pytest.mark.parametrize(
    ("name", "facts", "claimed"),
    [
        ("NARWHAL_TTFT_S", ("slo",), "slo"),
        ("NARWHAL_ROUTER_URL", ("router", "role_settings"), "router"),
        ("NARWHAL_MODEL_SOURCE", ("model",), "model"),
        ("NARWHAL_NODE_1_RDMA_GID_INDEX", ("fabric_test",), "fabric_test"),
        ("NARWHAL_NODE_2_SSH_PASSWORD", (), "no input"),
        ("NARWHAL_GPU_IDS", ("discovery",), None),
        ("PATH", (), None),
    ],
)
def test_each_variable_belongs_to_the_input_facts_that_digest_it(name, facts, claimed):
    assert inputs.digested_by(name) == facts
    assert inputs.claimed_by(name) == claimed


def test_node_number_reads_the_number_of_an_engine_or_router_role():
    assert inputs.node_number("engine-12") == 12
    assert inputs.node_number("router-2") == 2


@pytest.mark.parametrize(
    ("page", "url"),
    [
        ("measure/preflight.md#run-preflight", "measure/preflight/#run-preflight"),
        ("deploy/rerun.md", "deploy/rerun/"),
        ("troubleshooting/index.md#deploy", "troubleshooting/#deploy"),
        ("index.md", ""),
    ],
)
def test_recovery_url_names_the_published_page_of_a_docs_section(page, url):
    assert inputs.recovery_url(page) == inputs.DOCS + url


ENGINE_ENV = {
    "NARWHAL_ENGINE_IMAGE": "sha256:" + "e" * 64,
    "NARWHAL_ENGINE_MODEL_NAME": "m",
    "NARWHAL_MODEL_DIR": "/models/m",
    "NARWHAL_NODE_2_MODEL_DIR": "/other/m",
    "NARWHAL_RUN_DIR": "/runs",
    "NARWHAL_MODEL_CONFIG_SHA256": "c" * 64,
    "NARWHAL_MODEL_TREE_SHA256": "a" * 64,
    "NARWHAL_FABRIC_INTERFACE": "eth0",
    "NARWHAL_ENGINE_PORT": "8001",
    "NARWHAL_ATTEST_PORT": "9001",
    "NARWHAL_UCX_TCP_PORT_RANGE": "20000-20099",
    "NARWHAL_KV_SIDE_CHANNEL_PORT": "5601",
    "NARWHAL_NODE_1_IP": "10.0.0.1",
    "NARWHAL_NODE_2_IP": "10.0.0.2",
    "NARWHAL_NODE_2_URL": "http://10.0.0.2:8002",
    "NARWHAL_ENGINE_KEY": "key",
    "NARWHAL_ROUTER_TOKEN": "token",
    "NARWHAL_ROUTER_URL": "http://10.0.0.1:8000",
    "NARWHAL_NODE_1_URL": "http://10.0.0.1:8001",
}
FLEET = {
    "engine": {"engine_api_key_env": "NARWHAL_ENGINE_KEY"},
    "engines": [{"iid": "e1", "url": "${NARWHAL_NODE_1_URL}"}, {"iid": "e2", "url": "http://x"}],
}


def test_select_values_gives_an_engine_its_node_values_before_the_shared_ones():
    values = role_env.select_values("engine", 2, FLEET, ENGINE_ENV)

    assert values["NARWHAL_MODEL_DIR"] == "/other/m"
    assert values["NARWHAL_ENGINE_PORT"] == "8001"
    assert values["NARWHAL_ENGINE_API_KEY"] == values["NARWHAL_ENGINE_KEY"] == "key"
    assert (values["NARWHAL_NODE_1_IP"], values["NARWHAL_NODE_2_URL"]) == (
        "10.0.0.1",
        "http://10.0.0.2:8002",
    )
    assert values["NARWHAL_ENGINE_LAUNCH_CONFIG"] == "config/engine-launch.engine-2.json"
    assert (
        values["NARWHAL_CACHE_CAPTURE_HOOK"] == f"{role_env.HELPER_DIRECTORY}/cache_capture_hook.py"
    )
    assert "NARWHAL_ROUTER_TOKEN" not in values


def test_select_values_gives_an_sglang_engine_its_own_nccl_port():
    fleet = {**FLEET, "engine": {**FLEET["engine"], "backend": "sglang"}}
    env = {**ENGINE_ENV, "NARWHAL_NCCL_PORT": "5700", "NARWHAL_NODE_2_NCCL_PORT": "5702"}

    assert role_env.select_values("engine", 2, fleet, env)["NARWHAL_NCCL_PORT"] == "5702"
    with pytest.raises(ValueError, match="NARWHAL_NCCL_PORT is unset or empty"):
        role_env.select_values("engine", 2, fleet, ENGINE_ENV)
    assert "NARWHAL_NCCL_PORT" not in role_env.select_values("engine", 2, FLEET, env)


def test_select_values_gives_the_router_its_token_and_the_engine_urls_it_references():
    values = role_env.select_values("router", None, FLEET, ENGINE_ENV)

    assert values["NARWHAL_ROUTER_TOKEN"] == "token"
    assert values["NARWHAL_FLEET"] == "runs/deployment/fleet.json"
    assert values["NARWHAL_ROUTER_URL"] == "http://10.0.0.1:8000"
    assert values["NARWHAL_NODE_1_URL"] == "http://10.0.0.1:8001"
    assert "NARWHAL_ENGINE_API_KEY" not in values
    assert "NARWHAL_MODEL_DIR" not in values


@pytest.mark.parametrize(
    ("role", "node"), [("router", None), ("engine", 1)], ids=["router", "engine"]
)
def test_credential_names_cover_every_credential_value_of_a_role(role, node):
    values = role_env.select_values(role, node, FLEET, ENGINE_ENV)
    names = role_env.credential_names(FLEET)

    held = {name for name, value in values.items() if value in ("key", "token")}
    assert held
    assert held <= names
    assert not {"NARWHAL_FLEET", "NARWHAL_ENGINE_PORT"} & names


@pytest.mark.parametrize(
    ("role", "node", "env", "cause"),
    [
        ("engine", 1, {**ENGINE_ENV, "NARWHAL_RUN_DIR": ""}, "NARWHAL_RUN_DIR is unset or empty"),
        ("engine", 0, ENGINE_ENV, "positive node number"),
        ("engine", 1, {**ENGINE_ENV, "NARWHAL_MODEL_PATH": "/m/f"}, "NARWHAL_MODEL_PATH and"),
        (
            "router",
            None,
            {**ENGINE_ENV, "NARWHAL_ROUTER_TOKEN": ""},
            "NARWHAL_ROUTER_TOKEN is unset",
        ),
        ("witness", None, ENGINE_ENV, "role must be router or engine"),
    ],
)
def test_select_values_refuses_a_role_whose_values_are_missing(role, node, env, cause):
    with pytest.raises(ValueError, match=cause):
        role_env.select_values(role, node, FLEET, env)


def test_select_values_refuses_a_key_reference_to_a_variable_that_names_ssh():
    fleet = {**FLEET, "engine": {"engine_api_key_env": "NARWHAL_SSH_KEY"}}

    with pytest.raises(ValueError, match="deployment variable names"):
        role_env.select_values("engine", 1, fleet, {**ENGINE_ENV, "NARWHAL_SSH_KEY": "k"})


def test_select_values_by_reference_leaves_the_credentials_to_the_secrets():
    env = {
        k: v
        for k, v in ENGINE_ENV.items()
        if k not in ("NARWHAL_ENGINE_KEY", "NARWHAL_ROUTER_TOKEN")
    }

    values = role_env.select_values("router", None, FLEET, env, by_reference=True)

    assert "NARWHAL_ROUTER_TOKEN" not in values
    assert "NARWHAL_ENGINE_KEY" not in values


@pytest.mark.parametrize(
    ("role", "held"),
    [("engine", "NARWHAL_ENGINE_KEY holds the engine API key"), ("router", "NARWHAL_ROUTER_TOKEN")],
)
def test_select_values_by_reference_refuses_an_environment_that_holds_a_credential(role, held):
    env = {**ENGINE_ENV}
    if role == "router":
        del env["NARWHAL_ENGINE_KEY"]

    with pytest.raises(ValueError, match=held):
        role_env.select_values(role, 1, FLEET, env, by_reference=True)


def test_write_environment_writes_a_private_file_that_read_environment_reads(tmp_path):
    path = tmp_path / "engine-1.env"
    values = {"NARWHAL_B": "two words", "NARWHAL_A": "it's"}

    role_env.write_environment(path, values)

    assert role_env.read_environment(path) == values
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text().startswith("export NARWHAL_A=")


def test_read_environment_refuses_a_line_that_exports_no_variable(tmp_path):
    path = tmp_path / "role.env"
    path.write_text("export A=1\nB=2\n")

    with pytest.raises(ValueError, match="line 2: expected export NAME=value"):
        role_env.read_environment(path)
