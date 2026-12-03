"""Reading fleet files: format, header, layout, value types, engines and blocks."""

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

# Every object in the fleet layout, as a dotted path into the complete fleet.
SECTIONS = [
    "",
    "slo",
    "controller",
    "controller.thresholds",
    "controller.reactive",
    "serving",
    "engine",
    "recovery",
    "recovery.health",
    "profiles",
    "hardware",
    "engine_contract",
    "engines.0",
    "engines.0.shared_device",
]


def label(dotted: str) -> str:
    """Return how an error names a dotted fleet path: `engines.0.url` is `engines[0].url`."""
    return dotted.replace("engines.0", "engines[0]")


def test_load_returns_the_config_the_file_describes_with_defaults_elsewhere(fleet, write_fleet):
    expected = FleetConfig(
        model="test-model",
        engines=[
            EngineSpec("p0", "http://p0:8000", Role.PREFILL),
            EngineSpec("d0", "http://d0:8000"),
        ],
        slo=SLO(ttft_s=2.0, tpot_s=0.1),
        control_connections=4,
    )

    assert load(write_fleet(fleet)) == expected


def test_load_accepts_a_str_path_and_fleet_config_load_agrees(fleet, write_fleet):
    path = write_fleet(fleet)

    assert load(str(path)) == FleetConfig.load(path)


def test_load_records_the_sha256_of_the_file_bytes(fleet, write_fleet):
    path = write_fleet(fleet)

    assert load(path).source_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_shipped_example_fleet_loads():
    config = load(EXAMPLE)

    assert [(e.iid, e.role) for e in config.engines] == [("n0", Role.PREFILL), ("n1", Role.DECODE)]


@pytest.mark.parametrize(
    ("name", "error"),
    [("missing.json", FileNotFoundError), (".", IsADirectoryError)],
    ids=["missing", "directory"],
)
def test_load_raises_os_error_for_a_path_it_cannot_read(tmp_path, name, error):
    with pytest.raises(error):
        load(tmp_path / name)


@pytest.mark.parametrize(
    ("content", "error"),
    [
        (b'{"model": ', json.JSONDecodeError),
        (b'{"model": "\xff"}', UnicodeDecodeError),
        (b"[]", ValueError),
    ],
    ids=["not-json", "not-utf8", "array"],
)
def test_load_rejects_a_file_that_is_not_a_json_object(write_fleet, content, error):
    with pytest.raises(error):
        load(write_fleet(content))


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_load_rejects_a_non_finite_json_literal(fleet, write_fleet, literal):
    text = json.dumps(fleet).replace('"tpot_s": 0.1', f'"tpot_s": {literal}')

    with pytest.raises(ValueError, match=literal):
        load(write_fleet(text))


@pytest.mark.parametrize("number", ["1e999", "9" * 400], ids=["float", "integer"])
def test_load_rejects_a_number_too_large_for_a_float(fleet, write_fleet, number):
    text = json.dumps(fleet).replace(
        '"tpot_s": 0.1', f'"tpot_s": 0.1, "router_overhead_s": {number}'
    )

    with pytest.raises(ValueError, match=r"slo\.router_overhead_s"):
        load(write_fleet(text))


@pytest.mark.parametrize(
    "header",
    [
        pytest.param({"schema_version": 2}, id="no-schema"),
        pytest.param({"schema": "narwhal.state", "schema_version": 2}, id="other-schema"),
        pytest.param({"schema": "narwhal.fleet"}, id="no-version"),
        pytest.param({"schema": "narwhal.fleet", "schema_version": 1}, id="version-1"),
        pytest.param({"schema": "narwhal.fleet", "schema_version": 3}, id="version-3"),
        pytest.param({"schema": "narwhal.fleet", "schema_version": "2"}, id="version-string"),
        pytest.param({"schema": "narwhal.fleet", "schema_version": True}, id="version-boolean"),
    ],
)
def test_load_rejects_a_header_other_than_narwhal_fleet_version_2(fleet, write_fleet, header):
    del fleet["schema"], fleet["schema_version"]
    path = write_fleet(header | fleet)

    with pytest.raises(ValueError, match=rf"^{re.escape(str(path))}: .*schema"):
        load(path)


@pytest.mark.parametrize("key", ["model", "engines", "slo"])
def test_load_rejects_a_fleet_without_a_required_key(fleet, write_fleet, key):
    del fleet[key]

    with pytest.raises(ValueError, match=key):
        load(write_fleet(fleet))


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
    [*((section, []) for section in SECTIONS[1:]), ("slo", None)],
    ids=[*SECTIONS[1:], "slo-null"],
)
def test_load_rejects_a_section_that_is_not_an_object(complete_fleet, fleet_with, section, value):
    with pytest.raises(ValueError, match=re.escape(label(section))):
        load(fleet_with({section: value}, base=complete_fleet))


@pytest.mark.parametrize("value", [{}, "p0"], ids=["object", "string"])
def test_load_rejects_engines_that_are_not_a_list(fleet_with, value):
    with pytest.raises(ValueError, match="engines"):
        load(fleet_with({"engines": value}))


@pytest.mark.parametrize(
    "sections",
    [
        ["controller", "serving", "engine", "recovery", "profiles", "hardware", "engine_contract"],
        [
            "controller.thresholds",
            "controller.reactive",
            "recovery.health",
            "engines.0.shared_device",
        ],
    ],
    ids=["top-level", "nested"],
)
def test_load_reads_a_null_optional_section_as_omitted(fleet, fleet_with, write_fleet, sections):
    assert load(fleet_with(dict.fromkeys(sections))) == load(write_fleet(fleet))


def test_load_reports_every_layout_and_type_problem_in_one_error(fleet_with):
    path = fleet_with(
        {
            "controller.reactive.windows_s": 1.0,
            "controller.monitor_interval_s": "1",
            "serving.max_connections": 1.5,
            "engine.tokenize": "yes",
        }
    )

    with pytest.raises(ValueError, match=rf"^{re.escape(str(path))}: ") as excinfo:
        load(path)
    for name in ("windows_s", "monitor_interval_s", "max_connections", "tokenize"):
        assert name in str(excinfo.value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("controller.advisory", 1),
        ("controller.reactive.decode_recovery", 0),
        ("engine.tokenize", "true"),
        ("recovery.resume", 1),
        ("engines.0.pin", "true"),
        ("serving.prefill_on_decode", 1),
        ("engine_contract.enforce_handshake_compat", 1),
        ("engine_contract.cross_layers_blocks", 0),
        ("controller.min_prefill", 1.0),
        ("controller.thresholds.sustained_intervals", True),
        ("recovery.health.min_samples", 2.5),
        ("serving.max_connections", "64"),
        ("serving.queue_capacity", True),
        ("hardware.tensor_parallel", 2.0),
        ("engine_contract.kv_heads", "8"),
        ("slo.ttft_s", "2"),
        ("controller.reactive.window_s", True),
        ("profiles.max_decode_fit_mape", "0.04"),
        ("engines.0.shared_device.device_allowance", True),
        ("model", 1),
        ("slo.origin", 1),
        ("profiles.path", 1),
        ("engine.backend", 1),
        ("engine.first_token_calibration_path", 1),
        ("engines.0.iid", 1),
        ("engines.0.role", 1),
        ("hardware.accelerator", 1),
        ("engine_contract.image_digest", 1),
    ],
)
def test_load_rejects_a_value_of_the_wrong_type(complete_fleet, fleet_with, field, value):
    with pytest.raises(ValueError, match=re.escape(label(field))):
        load(fleet_with({field: value}, base=complete_fleet))


@pytest.mark.parametrize(
    ("block", "value", "field"),
    [
        pytest.param("slo", {"tpot_s": 0.1}, "slo.ttft_s", id="slo-ttft"),
        pytest.param("slo", {"ttft_s": 2.0}, "slo.tpot_s", id="slo-tpot"),
        pytest.param(
            "hardware",
            {"accelerators_per_engine": 1, "tensor_parallel": 1},
            "hardware.accelerator",
            id="hardware-accelerator",
        ),
        pytest.param(
            "hardware",
            {"accelerator": "a", "tensor_parallel": 1},
            "hardware.accelerators_per_engine",
            id="hardware-accelerators",
        ),
        pytest.param(
            "engines.0.shared_device",
            {"group": "g0", "device_allowance": 0.9, "gpu_memory_utilization": 0.4},
            "engines[0].shared_device.gpu_uuid",
            id="shared-device-gpu",
        ),
    ],
)
def test_load_rejects_a_block_without_a_required_field(
    complete_fleet, fleet_with, block, value, field
):
    with pytest.raises(ValueError, match=re.escape(field)):
        load(fleet_with({block: value}, base=complete_fleet))


def test_load_rejects_a_fleet_with_no_engines(fleet_with):
    with pytest.raises(ValueError, match="engines"):
        load(fleet_with({"engines": []}))


def test_load_rejects_two_engines_with_the_same_iid(fleet_with):
    path = fleet_with({"engines.1.iid": "p0"})

    with pytest.raises(ValueError, match=re.escape(str(path))):
        load(path)


def test_load_names_every_engine_entry_missing_its_iid_or_url(fleet_with):
    with pytest.raises(ValueError, match=r"engines\[0\].*'iid'") as excinfo:
        load(fleet_with({"engines": [{"url": "http://p0:8000"}, {"iid": "d0"}]}))
    assert re.search(r"engines\[1\].*'url'", str(excinfo.value))


def test_load_rejects_a_role_other_than_prefill_or_decode(fleet_with):
    with pytest.raises(ValueError, match=r"engines\[0\]\.role"):
        load(fleet_with({"engines.0.role": "both"}))


def test_load_removes_trailing_slashes_from_an_engine_url(fleet_with):
    config = load(fleet_with({"engines.0.url": "http://p0:8000//"}))

    assert config.engines[0].url == "http://p0:8000"


def test_load_resolves_whole_value_environment_references_in_endpoints(fleet_with, monkeypatch):
    monkeypatch.setenv("NARWHAL_TEST_URL", "http://resolved:9000/")
    monkeypatch.setenv("NARWHAL_TEST_ATTESTATION", "http://resolved:9010/v1/attestation")
    path = fleet_with(
        {
            "engines.0.url": "${NARWHAL_TEST_URL}",
            "engines.0.attestation_url": "${NARWHAL_TEST_ATTESTATION}",
        }
    )

    engine = load(path).engines[0]

    assert (engine.url, engine.attestation_url) == (
        "http://resolved:9000",
        "http://resolved:9010/v1/attestation",
    )


def test_load_names_the_endpoint_and_variable_of_an_unset_reference(fleet_with, monkeypatch):
    monkeypatch.delenv("NARWHAL_TEST_UNSET", raising=False)

    with pytest.raises(ValueError, match=r"engines\[1\]\.url.*NARWHAL_TEST_UNSET"):
        load(fleet_with({"engines.1.url": "${NARWHAL_TEST_UNSET}"}))


def test_load_keeps_references_outside_whole_endpoint_values_literal(fleet_with, monkeypatch):
    monkeypatch.setenv("NARWHAL_TEST_URL", "http://resolved:9000")
    path = fleet_with(
        {
            "engines.0.url": "$NARWHAL_TEST_URL",
            "model": "${NARWHAL_TEST_URL}",
            "profiles.path": "${NARWHAL_TEST_URL}/profiles.json",
        }
    )

    config = load(path)

    assert config.engines[0].url == "$NARWHAL_TEST_URL"
    assert config.model == "${NARWHAL_TEST_URL}"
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


def test_load_rejects_a_null_handshake_check_on_a_backend_that_has_one(fleet_with):
    path = fleet_with(
        {"engine_contract": {"engine_version": "1", "enforce_handshake_compat": None}}
    )

    with pytest.raises(ValueError, match=r"engine_contract\.enforce_handshake_compat"):
        load(path)


def test_load_reads_a_null_handshake_check_on_a_backend_without_one(fleet_with):
    path = fleet_with(
        {
            "engine.backend": "sglang",
            "engine_contract": {"engine_version": "1", "enforce_handshake_compat": None},
        }
    )

    contract = load(path).engine_contract

    assert contract is not None
    assert contract.enforce_handshake_compat is None


def test_read_engine_spec_reads_one_entry_with_its_defaults():
    spec = read_engine_spec({"iid": "e0", "url": "http://e0:8000/", "_note": "x"})

    assert spec == EngineSpec("e0", "http://e0:8000")


@pytest.mark.parametrize(
    ("kwargs", "name"), [({}, "engine"), ({"label": "engines[3]"}, "engines[3]")]
)
def test_read_engine_spec_names_each_problem_with_its_label(kwargs, name):
    entry = {"iid": 1, "url": "http://e0:8000", "role": "x"}

    with pytest.raises(ValueError, match=rf"{re.escape(name)}\.iid.*{re.escape(name)}\.role"):
        read_engine_spec(entry, **kwargs)


def test_read_engine_spec_ignores_unknown_keys_unless_strict():
    entry = {"iid": "e0", "url": "http://e0:8000", "future": 1}

    assert read_engine_spec(entry, strict=False) == EngineSpec("e0", "http://e0:8000")
    with pytest.raises(ValueError, match="'future'"):
        read_engine_spec(entry)
