"""Tests for the loading of fleet files and the problems that it reports."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from narwhal.config import SLO, EngineContract, EngineSpec, FleetConfig
from narwhal.config.loading import load, read_engine_spec
from narwhal.types import Role

EXAMPLE = Path(__file__).parents[2] / "config" / "fleet.example.json"

SECTIONS = [
    *["", "slo", "controller", "controller.thresholds", "controller.reactive", "serving"],
    *["engine", "recovery", "recovery.health", "profiles", "hardware", "engine_contract"],
    *["engines.0", "engines.0.shared_device"],
]
OPTIONAL = [section for section in SECTIONS if section not in ("", "slo", "engines.0")]


def label(dotted: str) -> str:
    """Dotted path with its list indexes in brackets."""
    return re.sub(r"\.(\d+)", r"[\1]", dotted)


def test_load_returns_the_config_the_file_describes_with_defaults_elsewhere(fleet, write_fleet):
    path = write_fleet(fleet)

    config = load(str(path))

    engines = [EngineSpec("p0", "http://p0:8000", Role.PREFILL), EngineSpec("d0", "http://d0:8000")]
    slo = SLO(ttft_s=2.0, tpot_s=0.1)
    assert config == FleetConfig("test-model", engines, slo, control_connections=4)
    assert config.source_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_shipped_example_fleet_loads():
    config = load(EXAMPLE)

    assert [(e.iid, e.role) for e in config.engines] == [("n0", Role.PREFILL), ("n1", Role.DECODE)]


@pytest.mark.parametrize(
    ("content", "error"),
    [(b'{"model": ', json.JSONDecodeError), (b'"\xff"', UnicodeDecodeError), (b"[]", ValueError)],
    ids=["not-json", "not-utf8", "array"],
)
def test_load_rejects_a_file_that_is_not_a_json_object(write_fleet, content, error):
    with pytest.raises(error):
        load(write_fleet(content))


@pytest.mark.parametrize(
    ("number", "problem"),
    [("-Infinity", "-Infinity"), ("1e999", "slo.tpot_s"), ("9" * 400, "slo.tpot_s")],
    ids=["infinity", "float-overflow", "integer-overflow"],
)
def test_load_rejects_a_number_that_is_not_a_finite_float(fleet, write_fleet, number, problem):
    text = json.dumps(fleet).replace('"tpot_s": 0.1', f'"tpot_s": {number}')

    with pytest.raises(ValueError, match=re.escape(problem)):
        load(write_fleet(text))


@pytest.mark.parametrize(
    "header",
    [
        {"schema_version": 2},
        {"schema": "narwhal.state", "schema_version": 2},
        *({"schema": "narwhal.fleet", "schema_version": v} for v in (1, 3, "2")),
    ],
    ids=["no-schema", "other-schema", "v1", "v3", "version-string"],
)
def test_load_rejects_a_header_other_than_narwhal_fleet_version_2(fleet, write_fleet, header):
    del fleet["schema"], fleet["schema_version"]
    path = write_fleet(header | fleet)

    with pytest.raises(ValueError, match=rf"^{re.escape(str(path))}: .*schema"):
        load(path)


@pytest.mark.parametrize("section", SECTIONS, ids=lambda s: s or "top-level")
def test_load_rejects_an_unknown_key_naming_its_section(complete_fleet, fleet_with, section):
    path = fleet_with({f"{section}.mystery" if section else "mystery": 1}, base=complete_fleet)

    with pytest.raises(ValueError, match="'mystery'") as excinfo:
        load(path)
    assert label(section) in str(excinfo.value)


def test_load_ignores_keys_that_start_with_an_underscore(complete_fleet, fleet_with, write_fleet):
    notes = {f"{section}._note" if section else "_note": "x" for section in SECTIONS}

    assert load(fleet_with(notes, base=complete_fleet)) == load(write_fleet(complete_fleet))


@pytest.mark.parametrize(
    ("section", "value"),
    [*((section, []) for section in SECTIONS[1:]), ("slo", None), ("engines", {})],
    ids=[*SECTIONS[1:], "slo-null", "engines-object"],
)
def test_load_rejects_a_section_of_the_wrong_type(complete_fleet, fleet_with, section, value):
    with pytest.raises(ValueError, match=re.escape(label(section))):
        load(fleet_with({section: value}, base=complete_fleet))


@pytest.mark.parametrize("nested", [False, True], ids=["top-level", "nested"])
def test_load_reads_a_null_optional_section_as_omitted(fleet, fleet_with, write_fleet, nested):
    sections = [section for section in OPTIONAL if ("." in section) == nested]

    assert load(fleet_with(dict.fromkeys(sections))) == load(write_fleet(fleet))


def test_load_reports_every_layout_and_type_problem_in_one_error(fleet_with):
    path = fleet_with({"serving.mystery": 1, "slo.origin": 1, "engines": [{}]})

    with pytest.raises(ValueError, match=rf"^{re.escape(str(path))}: ") as excinfo:
        load(path)
    for name in ("serving", "mystery", "slo.origin", "'iid'", "'url'"):
        assert name in str(excinfo.value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("controller.advisory", 1),
        ("engines.0.pin", "true"),
        ("engine_contract.enforce_handshake_compat", 1),
        ("controller.thresholds.sustained_intervals", True),
        ("serving.max_connections", "64"),
        ("hardware.tensor_parallel", 2.0),
        ("slo.ttft_s", "2"),
        ("engines.0.shared_device.device_allowance", True),
        ("model", 1),
        ("engines.0.iid", 1),
        ("engines.0.role", "both"),
    ],
)
def test_load_rejects_a_value_it_cannot_read(complete_fleet, fleet_with, field, value):
    with pytest.raises(ValueError, match=re.escape(label(field))):
        load(fleet_with({field: value}, base=complete_fleet))


@pytest.mark.parametrize(
    ("section", "field"),
    [
        ("", "model"),
        ("", "slo"),
        ("slo", "ttft_s"),
        ("hardware", "accelerators_per_engine"),
        ("engines.0.shared_device", "gpu_uuid"),
    ],
)
def test_load_rejects_a_fleet_without_a_required_field(complete_fleet, write_fleet, section, field):
    node = complete_fleet
    for part in filter(None, section.split(".")):
        node = node[int(part)] if part.isdigit() else node[part]
    del node[field]

    with pytest.raises(ValueError, match=re.escape(label(field))):
        load(write_fleet(complete_fleet))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("engines.0.url", "node0:8000"),
        ("engines.0.url", "https://node0:8000"),
        ("engines.0.url", "http://:8000"),
        ("engines.0.url", "http://node0:port"),
        ("engines.0.attestation_url", "node0:8010/v1/attestation"),
        ("engines.0.iid", ""),
        ("model", " "),
    ],
)
def test_load_rejects_an_endpoint_without_a_host_and_an_empty_name(fleet_with, field, value):
    with pytest.raises(ValueError, match=field.replace("engines.0", r"engines\[0\]")):
        load(fleet_with({field: value}))


def test_an_endpoint_error_names_the_variable_and_hides_its_value(monkeypatch):
    monkeypatch.setenv("ENGINE_URL", "https://user:secret@node0:8000")

    with pytest.raises(ValueError, match=r"\$\{ENGINE_URL\}") as excinfo:
        read_engine_spec({"iid": "n0", "url": "${ENGINE_URL}"})

    assert "secret" not in str(excinfo.value)


def test_load_rejects_a_repeated_iid(fleet_with):
    path = fleet_with({"engines.1.iid": "p0"})

    with pytest.raises(ValueError, match=re.escape(str(path))):
        load(path)


def test_load_resolves_environment_references_that_fill_a_whole_endpoint(fleet_with, monkeypatch):
    monkeypatch.setenv("NARWHAL_TEST_URL", "http://resolved:9000//")
    path = fleet_with(
        {
            "engines.0.url": "${NARWHAL_TEST_URL}",
            "engines.1.url": "http://$NARWHAL_TEST_URL",
            "model": "${NARWHAL_TEST_URL}",
            "profiles.path": "${NARWHAL_TEST_URL}/profiles.json",
        }
    )

    config = load(path)

    assert config.engines[0].url == "http://resolved:9000"
    assert (config.engines[1].url, config.model) == (
        "http://$NARWHAL_TEST_URL",
        "${NARWHAL_TEST_URL}",
    )
    assert config.profiles_path == Path("${NARWHAL_TEST_URL}/profiles.json")


@pytest.mark.parametrize(
    ("engine", "connector", "handshake"),
    [
        ({}, "NixlConnector", True),
        ({"engine.backend": "sglang"}, "mooncake", None),
        ({"engine.backend": "trtllm"}, "UCX", None),
        ({"engine.backend": "trtllm", "engine.connector": "nixl"}, "NIXL", None),
    ],
    ids=["vllm", "sglang", "trtllm-ucx", "trtllm-nixl"],
)
def test_load_fills_an_omitted_contract_connector_and_handshake_from_the_backend(
    fleet_with, engine, connector, handshake
):
    path = fleet_with({"engine_contract": {"engine_version": "1"}, **engine})

    assert load(path).engine_contract == EngineContract(
        engine_version="1", connector=connector, enforce_handshake_compat=handshake
    )


def test_read_engine_spec_names_each_problem_with_its_label():
    entry = {"iid": 1, "url": "http://e0:8000", "role": "x"}

    with pytest.raises(ValueError, match=r"engines\[3\]\.iid.*engines\[3\]\.role"):
        read_engine_spec(entry, "engines[3]")


def test_read_engine_spec_reads_one_entry_and_rejects_unknown_keys_when_strict():
    entry = {"iid": "e0", "url": "http://e0:8000/", "_note": "x", "future": 1}

    assert read_engine_spec(entry, strict=False) == EngineSpec("e0", "http://e0:8000")
    with pytest.raises(ValueError, match="'future'"):
        read_engine_spec(entry)
