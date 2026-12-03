"""Test fleet documents, saved fleet files and `inspect_config`."""

from __future__ import annotations

import json

import pytest

from narwhal.config.inspection import inspect_config
from narwhal.config.loading import load
from narwhal.config.serialization import document

# Keys a fleet document omits while they hold their defaults.
OMITTED_AT_DEFAULT = (
    *("hardware", "engine_contract", "slo.router_overhead_s", "slo.origin"),
    *("engines.*.pin", "engines.*.attestation_url", "engines.*.shared_device"),
)
DERIVED_LIMITS = (
    *("engine_count", "control_connections", "data_keepalive_connections"),
    *("control_keepalive_connections", "max_concurrent", "http_retained_limit"),
    "uvicorn_graceful_timeout_s",
)


def layout(node: object, prefix: str = "") -> set[str]:
    """List the dotted key paths of a fleet document, with `*` for list items."""
    if isinstance(node, list):
        return set().union(*(layout(item, f"{prefix}*.") for item in node))
    if isinstance(node, dict):
        return set().union(*({prefix + k} | layout(v, f"{prefix}{k}.") for k, v in node.items()))
    return set()


def test_document_of_a_minimal_fleet_spells_out_every_default_section(
    fleet, complete_fleet, write_fleet
):
    keys = layout(document(load(write_fleet(fleet))))

    assert keys == {k for k in layout(complete_fleet) if not k.startswith(OMITTED_AT_DEFAULT)}


def test_document_of_a_complete_fleet_is_the_file_it_was_loaded_from(complete_fleet, write_fleet):
    assert document(load(write_fleet(complete_fleet))) == complete_fleet


@pytest.mark.parametrize(
    ("base", "settings"),
    [
        ("fleet", {}),
        ("complete_fleet", {}),
        ("fleet", {"engine.backend": "sglang", "engine_contract": {"engine_version": "1"}}),
    ],
    ids=["minimal", "complete", "contract-without-handshake-check"],
)
def test_a_saved_config_loads_back_equal(request, fleet_with, tmp_path, base, settings):
    config = load(fleet_with(settings, base=request.getfixturevalue(base)))
    saved = tmp_path / "saved.json"

    config.save(saved)

    assert load(saved) == config


def test_inspect_config_resolves_the_source_working_directory_and_artifact_paths(
    fleet_with, tmp_path, monkeypatch
):
    root = tmp_path.resolve()
    path = fleet_with({"profiles.path": "runs/p.json", "recovery.state_path": str(root / "s.json")})
    (root / "work").mkdir()
    (root / "link.json").symlink_to(path)
    monkeypatch.chdir(root / "work")

    result = inspect_config(load(path), "../link.json")

    assert (result["schema"], result["scope"]) == ("narwhal.effective-config", "fleet_file")
    assert (result["source"], result["working_directory"]) == (str(path), str(root / "work"))
    assert result["artifact_paths"] == {
        "profiles": str(root / "work" / "runs" / "p.json"),
        "state": str(root / "s.json"),
        "journal": str(root / "work" / "runs" / "journal.jsonl"),
    }


def test_inspect_config_settings_spell_out_omitted_optional_values(fleet, write_fleet):
    config = load(write_fleet(fleet))
    expected = document(config) | {"engine_contract": None, "hardware": None}
    for row in expected["engines"]:
        row.update(pin=False, attestation_url="", shared_device=None)

    assert inspect_config(config, "fleet.json")["settings"] == expected


def test_inspect_config_shows_resolved_endpoints_and_never_the_engine_key(
    complete_fleet, fleet_with, monkeypatch
):
    monkeypatch.setenv("NARWHAL_TEST_URL", "http://resolved:9000")
    monkeypatch.setenv("NARWHAL_TEST_ENGINE_KEY", "secret-engine-key")
    path = fleet_with({"engines.2.url": "${NARWHAL_TEST_URL}"}, base=complete_fleet)

    result = inspect_config(load(path), path)

    assert result["settings"]["engines"][2]["url"] == "http://resolved:9000"
    assert result["settings"]["engine"]["engine_api_key_env"] == "NARWHAL_TEST_ENGINE_KEY"
    assert "secret-engine-key" not in json.dumps(result)


def test_inspect_config_derives_the_serving_limits(complete_fleet, write_fleet):
    path = write_fleet(complete_fleet)

    result = inspect_config(load(path), path)

    assert result["derived"] == dict(zip(DERIVED_LIMITS, (3, 9, 32, 4, 64, 72, 10), strict=True))
