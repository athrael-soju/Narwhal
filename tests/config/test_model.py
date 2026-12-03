"""The configuration dataclasses and the endpoint reference resolver."""

from __future__ import annotations

import re
from dataclasses import replace

import pytest

from narwhal.config import EngineContract, EngineSpec, FleetConfig
from narwhal.config.environment import resolve_endpoint

COMPLETENESS_FIELDS = [
    "attention_backend",
    "connector_version",
    "cross_layers_blocks",
    "head_size",
    "hidden_layers",
    "hybrid_kv_cache_manager",
    "kv_cache_dtype",
    "kv_heads",
    "kv_role",
    "model_architecture",
    "model_dtype",
    "speculative_config",
    "transfer_mode",
    "transfer_version",
]


@pytest.mark.parametrize(
    ("backend", "connector", "dialect"),
    [
        ("vllm", "nixl", "vllm"),
        ("sglang", "mooncake", "sglang"),
        ("trtllm", "ucx", "trtllm"),
        ("llamacpp", "slot-file", "llamacpp"),
    ],
)
def test_fleet_config_takes_an_unset_connector_and_dialect_from_its_backend(
    config, backend, connector, dialect
):
    config = replace(config, backend=backend, connector="", dialect="")

    assert (config.connector, config.dialect) == (connector, dialect)


def test_fleet_config_keeps_an_explicit_connector(config):
    assert replace(config, backend="trtllm", connector="nixl", dialect="").connector == "nixl"


def test_fleet_config_rejects_a_non_finite_setting(config):
    with pytest.raises(ValueError, match="monitor_interval_s"):
        replace(config, monitor_interval_s=float("nan"))


@pytest.mark.parametrize(
    ("configured", "engine_count", "resolved"), [(0, 2, 4), (0, 6, 12), (7, 2, 7)]
)
def test_resolved_control_connections_defaults_to_two_per_engine_and_at_least_four(
    config, configured, engine_count, resolved
):
    config = replace(
        config,
        control_connections=configured,
        engines=[EngineSpec(f"e{n}", f"http://e{n}:8000") for n in range(engine_count)],
    )

    assert config.resolved_control_connections() == resolved
    assert config.control_connections == configured


@pytest.mark.parametrize(("first_token", "deadline"), [(2.5, 5.0), (9.0, 9.0)])
def test_probe_deadline_is_the_longer_of_the_first_token_and_health_timeouts(
    config, first_token, deadline
):
    assert replace(config, first_token_timeout_s=first_token).probe_deadline_s() == deadline


def test_a_fleet_without_a_credential_variable_sends_no_engine_credential(config):
    assert config.engine_auth_mode() == "boundary"
    assert config.resolve_engine_key() is None
    assert config.engine_headers() == {}


def test_a_fleet_with_a_credential_variable_sends_its_value_as_a_bearer_token(config, monkeypatch):
    monkeypatch.setenv("NARWHAL_TEST_KEY", "key-1")
    config = replace(config, engine_api_key_env="NARWHAL_TEST_KEY")

    assert config.engine_auth_mode() == "engine-credential"
    assert config.engine_headers() == {"authorization": "Bearer key-1"}


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_the_engine_key_names_its_variable_when_that_is_unset_or_empty(config, set_env, value):
    set_env("NARWHAL_TEST_KEY", value)
    config = replace(config, engine_api_key_env="NARWHAL_TEST_KEY")

    with pytest.raises(ValueError, match="NARWHAL_TEST_KEY"):
        config.engine_headers()


def test_from_env_loads_the_fleet_file_narwhal_fleet_names(fleet, write_fleet, monkeypatch):
    path = write_fleet(fleet)
    monkeypatch.setenv("NARWHAL_FLEET", str(path))

    assert FleetConfig.from_env() == FleetConfig.load(path)


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_from_env_names_narwhal_fleet_when_it_is_unset_or_empty(set_env, value):
    set_env("NARWHAL_FLEET", value)

    with pytest.raises(RuntimeError, match="NARWHAL_FLEET"):
        FleetConfig.from_env()


def test_an_empty_contract_is_missing_every_completeness_field():
    assert EngineContract().missing() == COMPLETENESS_FIELDS


def test_a_false_layout_flag_counts_as_set():
    assert "cross_layers_blocks" not in EngineContract(cross_layers_blocks=False).missing()


def test_contract_missing_checks_only_the_attested_fields():
    assert EngineContract().missing(["kv_heads", "engine_version"]) == ["kv_heads"]
    assert EngineContract().missing([]) == []


@pytest.mark.parametrize(("backend", "count"), [("vllm", 14), ("sglang", 9), ("llamacpp", 0)])
def test_fleet_contract_missing_lists_the_unset_fields_its_backend_attests(config, backend, count):
    contract = EngineContract(engine_version="1")
    config = replace(config, backend=backend, connector="", dialect="", engine_contract=contract)

    assert len(config.contract_missing() or []) == count


def test_fleet_contract_missing_is_none_without_a_contract(config):
    assert config.contract_missing() is None


def test_contract_fingerprint_is_stable_for_stored_artifacts():
    assert EngineContract(engine_version="1").fingerprint() == "b6300925aff29806"


def test_contract_fingerprint_changes_with_every_field():
    base = EngineContract()

    def changed(value: object) -> object:
        if isinstance(value, bool):
            return not value
        if value is None:
            return True
        return value + 1 if isinstance(value, int) else f"{value}x"

    prints = {
        replace(base, **{name: changed(value)}).fingerprint()
        for name, value in base.fields().items()
    }

    assert len(prints - {base.fingerprint()}) == len(base.fields())


@pytest.mark.parametrize("value", ["http://e0:8000", "", "$NARWHAL_TEST_URL"])
def test_resolve_endpoint_returns_a_value_without_a_reference_unchanged(monkeypatch, value):
    monkeypatch.setenv("NARWHAL_TEST_URL", "http://resolved:9000")

    assert resolve_endpoint(value, "engines[0].url") == value


def test_resolve_endpoint_returns_the_variable_a_whole_value_reference_names(monkeypatch):
    monkeypatch.setenv("NARWHAL_TEST_URL", "http://resolved:9000")

    assert resolve_endpoint("${NARWHAL_TEST_URL}", "engines[0].url") == "http://resolved:9000"


@pytest.mark.parametrize(
    "value",
    [
        "http://${NARWHAL_TEST_URL}/x",
        "${NARWHAL_TEST_URL:-http://e0:8000}",
        " ${NARWHAL_TEST_URL}",
        "${1NARWHAL_TEST_URL}",
    ],
    ids=["partial", "default-syntax", "leading-space", "not-a-name"],
)
def test_resolve_endpoint_rejects_a_reference_that_is_not_the_whole_value(monkeypatch, value):
    monkeypatch.setenv("NARWHAL_TEST_URL", "http://resolved:9000")

    with pytest.raises(ValueError, match=re.escape("engines[0].url")):
        resolve_endpoint(value, "engines[0].url")


@pytest.mark.parametrize(
    "resolved",
    [None, "", "  ", "${NARWHAL_TEST_OTHER}"],
    ids=["unset", "empty", "blank", "nested-reference"],
)
def test_resolve_endpoint_names_the_field_and_variable_it_cannot_resolve(set_env, resolved):
    set_env("NARWHAL_TEST_URL", resolved)

    with pytest.raises(ValueError, match=r"engines\[0\]\.url.*NARWHAL_TEST_URL"):
        resolve_endpoint("${NARWHAL_TEST_URL}", "engines[0].url")
