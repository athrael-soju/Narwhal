"""Test the config dataclasses and endpoint references."""

from __future__ import annotations

import re
from dataclasses import replace

import pytest

from narwhal.config import EngineContract, EngineSpec, FleetConfig
from narwhal.config.environment import resolve_endpoint

IDENTITY_FIELDS = {"engine_version", "image_digest", "connector", "enforce_handshake_compat"}
COMPLETENESS_FIELDS = sorted(EngineContract().fields().keys() - IDENTITY_FIELDS)


@pytest.mark.parametrize(
    ("backend", "connector", "resolved", "dialect"),
    [
        ("vllm", "", "nixl", "vllm"),
        ("sglang", "", "mooncake", "sglang"),
        ("trtllm", "nixl", "nixl", "trtllm"),
        ("llamacpp", "", "slot-file", "llamacpp"),
    ],
)
def test_fleet_config_takes_an_unset_connector_and_dialect_from_its_backend(
    config, backend, connector, resolved, dialect
):
    config = replace(config, backend=backend, connector=connector, dialect="")

    assert (config.connector, config.dialect) == (resolved, dialect)


def test_fleet_config_rejects_a_non_finite_setting(config):
    with pytest.raises(ValueError, match="monitor_interval_s"):
        replace(config, monitor_interval_s=float("nan"))


@pytest.mark.parametrize(("configured", "engines", "resolved"), [(0, 2, 4), (0, 6, 12), (7, 2, 7)])
def test_resolved_control_connections_defaults_to_two_per_engine_and_at_least_four(
    config, configured, engines, resolved
):
    specs = [EngineSpec(f"e{n}", f"http://e{n}:8000") for n in range(engines)]

    config = replace(config, control_connections=configured, engines=specs)

    assert config.resolved_control_connections() == resolved


@pytest.mark.parametrize(("first_token", "deadline"), [(2.5, 5.0), (9.0, 9.0)])
def test_probe_deadline_is_the_longer_of_the_first_token_and_health_timeouts(
    config, first_token, deadline
):
    assert replace(config, first_token_timeout_s=first_token).probe_deadline_s() == deadline


@pytest.mark.parametrize(
    ("variable", "mode", "headers"),
    [
        ("", "boundary", {}),
        ("NARWHAL_TEST_KEY", "engine-credential", {"authorization": "Bearer k"}),
    ],
    ids=["no-variable", "variable"],
)
def test_engine_headers_carry_the_named_credential_as_a_bearer_token(
    config, monkeypatch, variable, mode, headers
):
    monkeypatch.setenv("NARWHAL_TEST_KEY", "k")
    config = replace(config, engine_api_key_env=variable)

    assert (config.engine_auth_mode(), config.engine_headers()) == (mode, headers)


def test_engine_headers_name_a_credential_variable_that_is_unset(config, monkeypatch):
    monkeypatch.delenv("NARWHAL_TEST_KEY", raising=False)
    config = replace(config, engine_api_key_env="NARWHAL_TEST_KEY")

    with pytest.raises(ValueError, match="NARWHAL_TEST_KEY"):
        config.engine_headers()


def test_from_env_loads_the_fleet_file_narwhal_fleet_names(fleet, write_fleet, monkeypatch):
    path = write_fleet(fleet)
    monkeypatch.setenv("NARWHAL_FLEET", str(path))

    assert FleetConfig.from_env() == FleetConfig.load(path)


def test_from_env_names_narwhal_fleet_when_it_is_empty(monkeypatch):
    monkeypatch.setenv("NARWHAL_FLEET", "")

    with pytest.raises(RuntimeError, match="NARWHAL_FLEET"):
        FleetConfig.from_env()


@pytest.mark.parametrize(
    ("contract", "attested", "missing"),
    [
        (EngineContract(), None, COMPLETENESS_FIELDS),
        (EngineContract(cross_layers_blocks=False), ["cross_layers_blocks"], []),
        (EngineContract(), ["kv_heads", "engine_version"], ["kv_heads"]),
    ],
    ids=["empty", "false-flag-counts-as-set", "attested-subset"],
)
def test_contract_missing_lists_the_unset_completeness_fields(contract, attested, missing):
    assert contract.missing(attested) == missing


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
        """Change `value` to another value of the same kind."""
        if isinstance(value, bool) or value is None:
            return not value
        return value + 1 if isinstance(value, int) else f"{value}x"

    prints = {replace(base, **{k: changed(v)}).fingerprint() for k, v in base.fields().items()}

    assert len(prints - {base.fingerprint()}) == len(base.fields())


@pytest.mark.parametrize(
    ("value", "variable"),
    [
        ("http://${NARWHAL_TEST_URL}/x", "http://resolved:9000"),
        ("${1NARWHAL_TEST_URL}", "http://resolved:9000"),
        ("${NARWHAL_TEST_URL}", None),
        ("${NARWHAL_TEST_URL}", "  "),
        ("${NARWHAL_TEST_URL}", "${NARWHAL_TEST_OTHER}"),
    ],
    ids=["partial", "not-a-name", "unset", "blank", "nested"],
)
def test_resolve_endpoint_names_the_field_of_a_reference_it_cannot_resolve(
    monkeypatch, value, variable
):
    monkeypatch.delenv("NARWHAL_TEST_URL", raising=False)
    if variable is not None:
        monkeypatch.setenv("NARWHAL_TEST_URL", variable)

    with pytest.raises(ValueError, match=re.escape("engines[0].url")):
        resolve_endpoint(value, "engines[0].url")
