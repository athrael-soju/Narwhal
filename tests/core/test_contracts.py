"""Tests for the contract manifest, versioned documents and document validation."""

from __future__ import annotations

import json

import pytest

from narwhal import contracts
from narwhal.contracts import (
    CONTRACTS,
    Contract,
    ContractVersionError,
    canonical_digest,
    manifest,
    read_json,
    read_jsonl,
    validate_any_document,
    validate_document,
    versioned,
)

DOCUMENTED = [
    ("fleet", "narwhal.fleet", 2),
    ("effective_config", "narwhal.effective-config", 2),
    ("profiles", "narwhal.profiles", 1),
    ("attestation", "narwhal.attestation", 2),
    ("handoff", "narwhal.handoff", 3),
    ("lease", "narwhal.router-lease", 1),
    ("lease_fence", "narwhal.lease-fence", 1),
    ("residency_state", "narwhal.residency-state", 1),
    ("witness", "narwhal.witness-lease", 1),
    ("lifecycle", "narwhal.lifecycle", 1),
    ("membership", "narwhal.membership", 1),
    ("engine_builds", "narwhal.engine-builds", 1),
    ("journal", "narwhal.journal", 1),
    ("state", "narwhal.state", 1),
    ("metrics", "narwhal.metrics", 4),
    ("command_result", "narwhal.command-result", 1),
    ("cli", "narwhal.contract-manifest", 1),
    ("diagnostic_bundle", "narwhal.diagnostic-bundle", 1),
    ("deployment_run", "narwhal.deployment-run", 7),
    ("deployment_status", "narwhal.deployment-status", 1),
    ("trial", "narwhal.capacity-trial", 1),
    ("release_manifest", "narwhal.release-manifest", 1),
]
# Earlier versions that a contract reads beside the one it writes.
OLDER = {"attestation": [1], "handoff": [2]}


@pytest.fixture
def migrating(monkeypatch: pytest.MonkeyPatch) -> str:
    """Contract at version 3 that also reads versions 1 and 2."""
    monkeypatch.setitem(CONTRACTS, "migrating", Contract("narwhal.migrating", 3, older=(1, 2)))
    return "migrating"


def test_the_manifest_lists_every_documented_interface_at_its_documented_version():
    document = manifest()

    assert validate_document(document, contracts.CLI) == 1
    rows = document["contracts"]
    assert {(key, row["schema"], row["write"]) for key, row in rows.items()} == set(DOCUMENTED)
    assert {key: row["read"] for key, row in rows.items()} == {
        key: [*OLDER.get(key, []), write] for key, _, write in DOCUMENTED
    }


def test_versioned_prefixes_the_body_with_its_schema_and_current_version():
    document = versioned(contracts.JOURNAL, {"rid": "r1"})

    assert document == {"schema": "narwhal.journal", "schema_version": 1, "rid": "r1"}
    assert validate_document(document, contracts.JOURNAL) == 1


@pytest.mark.parametrize("field", ["schema", "schema_version"])
def test_versioned_refuses_a_body_that_sets_a_schema_field(field):
    with pytest.raises(ValueError, match=field):
        versioned(contracts.STATE, {field: "x"})


def test_canonical_digest_ignores_key_order_and_whitespace():
    digest = canonical_digest({"b": [1, 2], "a": {"y": 1, "x": 2}})

    assert digest == canonical_digest(json.loads('{"a": {"x": 2, "y": 1}, "b": [1, 2]}'))
    assert digest != canonical_digest({"b": [2, 1], "a": {"y": 1, "x": 2}})


@pytest.mark.parametrize(
    ("document", "cause"),
    [
        (["schema"], "must be an object"),
        ({"schema": "narwhal.state", "schema_version": 1}, "'narwhal.state'"),
        ({"schema": "narwhal.journal"}, "no schema_version"),
        ({"schema": "narwhal.journal", "schema_version": True}, "nonnegative integer"),
        ({"schema": "narwhal.journal", "schema_version": "1"}, "nonnegative integer"),
        ({"schema": "narwhal.journal", "schema_version": 2}, "version 2 is newer than"),
        ({"schema": "narwhal.journal", "schema_version": 0}, "version 0 is not readable by"),
    ],
    ids=["list", "schema", "no-version", "bool", "string", "newer", "older"],
)
def test_validate_document_rejects_a_document_its_reader_cannot_read(document, cause):
    with pytest.raises(ContractVersionError, match=cause):
        validate_document(document, contracts.JOURNAL)


@pytest.mark.parametrize("version", [1, 2, 3])
def test_a_reader_accepts_each_older_version_its_contract_migrates(migrating, version):
    document = {"schema": "narwhal.migrating", "schema_version": version}

    assert validate_document(document, migrating) == version


def test_a_rejected_version_names_every_version_a_migrating_reader_reads(migrating):
    with pytest.raises(ContractVersionError, match="writes 3, reads 1, 2, 3"):
        validate_document({"schema": "narwhal.migrating", "schema_version": 4}, migrating)


def test_validate_any_document_returns_the_contract_whose_schema_matches():
    row = versioned(contracts.LIFECYCLE, {"event": "ready"})

    assert validate_any_document(row, (contracts.JOURNAL, contracts.LIFECYCLE)) == (
        contracts.LIFECYCLE,
        1,
    )


@pytest.mark.parametrize(
    ("document", "cause"),
    [
        ("row", "must be an object"),
        ({"schema": "narwhal.state"}, "one of narwhal.journal, narwhal.lifecycle"),
    ],
    ids=["not-object", "no-match"],
)
def test_validate_any_document_rejects_a_row_no_named_contract_accepts(document, cause):
    with pytest.raises(ContractVersionError, match=cause):
        validate_any_document(document, (contracts.JOURNAL, contracts.LIFECYCLE))


def test_read_jsonl_returns_each_data_or_meta_row_and_skips_blank_lines(tmp_path):
    rows = [versioned(contracts.JOURNAL, {"rid": "r0"}), {"meta": versioned(contracts.JOURNAL, {})}]
    path = tmp_path / "journal.jsonl"
    path.write_text(f"{json.dumps(rows[0])}\n\n{json.dumps(rows[1])}\n")

    assert read_jsonl(path, contracts.JOURNAL) == rows


@pytest.mark.parametrize(
    "bad",
    ['{"schema": "narwhal.journal", "schema_version": 9}', "{not json"],
    ids=["incompatible", "malformed"],
)
def test_read_jsonl_names_the_line_of_a_bad_row(tmp_path, bad):
    path = tmp_path / "journal.jsonl"
    path.write_text(json.dumps(versioned(contracts.JOURNAL, {})) + "\n" + bad + "\n")

    with pytest.raises(ContractVersionError, match=f"{path}:2: "):
        read_jsonl(path, contracts.JOURNAL)


def test_read_json_returns_a_compatible_document(tmp_path):
    path = tmp_path / "state.json"
    document = versioned(contracts.STATE, {"engines": []})
    path.write_text(json.dumps(document))

    assert read_json(path, contracts.STATE) == document


@pytest.mark.parametrize(
    ("text", "cause"),
    [("{", "malformed JSON"), ('{"schema": "narwhal.journal", "schema_version": 1}', "schema")],
    ids=["malformed", "other-schema"],
)
def test_read_json_rejects_an_unreadable_document(tmp_path, text, cause):
    path = tmp_path / "state.json"
    path.write_text(text)

    with pytest.raises(ContractVersionError, match=cause):
        read_json(path, contracts.STATE)
