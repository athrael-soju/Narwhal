"""Schema names and versions of the documents that Narwhal reads and writes."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

FLEET = "fleet"
EFFECTIVE_CONFIG = "effective_config"
PROFILES = "profiles"
HANDOFF = "handoff"
LEASE = "lease"
LEASE_FENCE = "lease_fence"
RESIDENCY_STATE = "residency_state"
WITNESS = "witness"
LIFECYCLE = "lifecycle"
JOURNAL = "journal"
STATE = "state"
METRICS = "metrics"
ATTESTATION = "attestation"
CLI = "cli"
COMMAND_RESULT = "command_result"
DIAGNOSTIC_BUNDLE = "diagnostic_bundle"
MEMBERSHIP = "membership"
ENGINE_BUILDS = "engine_builds"
DEPLOYMENT_RUN = "deployment_run"
DEPLOYMENT_STATUS = "deployment_status"
TRIAL = "trial"
RELEASE_MANIFEST = "release_manifest"

API_GROUP = "narwhal-inference.com"


@dataclass(frozen=True)
class Contract:
    """Schema name of a document with the versions that this build writes and reads."""

    schema: str
    current: int = 1
    older: tuple[int, ...] = ()

    def reads(self) -> tuple[int, ...]:
        """Schema versions that this build reads."""
        return (*self.older, self.current)


CONTRACTS: dict[str, Contract] = {
    FLEET: Contract("narwhal.fleet", 2),
    EFFECTIVE_CONFIG: Contract("narwhal.effective-config", 2),
    PROFILES: Contract("narwhal.profiles"),
    # Version 2, signed over no nonce, is what a router pair of mixed releases exchanges while it
    # upgrades one router at a time. The next major release drops it.
    HANDOFF: Contract("narwhal.handoff", 3, older=(2,)),
    LEASE: Contract("narwhal.router-lease"),
    LEASE_FENCE: Contract("narwhal.lease-fence"),
    RESIDENCY_STATE: Contract("narwhal.residency-state"),
    WITNESS: Contract("narwhal.witness-lease"),
    LIFECYCLE: Contract("narwhal.lifecycle"),
    MEMBERSHIP: Contract("narwhal.membership"),
    ENGINE_BUILDS: Contract("narwhal.engine-builds"),
    JOURNAL: Contract("narwhal.journal"),
    STATE: Contract("narwhal.state"),
    METRICS: Contract("narwhal.metrics", 4),
    ATTESTATION: Contract("narwhal.attestation", 2, (1,)),
    CLI: Contract("narwhal.contract-manifest"),
    COMMAND_RESULT: Contract("narwhal.command-result"),
    DIAGNOSTIC_BUNDLE: Contract("narwhal.diagnostic-bundle"),
    DEPLOYMENT_RUN: Contract("narwhal.deployment-run", 7),
    DEPLOYMENT_STATUS: Contract("narwhal.deployment-status"),
    TRIAL: Contract("narwhal.capacity-trial"),
    RELEASE_MANIFEST: Contract("narwhal.release-manifest"),
}


class ContractVersionError(ValueError):
    """Error for a document whose schema or version this build does not read."""

    pass


def current(name: str) -> int:
    """Schema version that this build writes for a contract."""
    return _contract(name).current


def versioned(name: str, body: Mapping[str, Any]) -> dict[str, Any]:
    """Document body with the schema name and current version of its contract."""
    spec = writer_contract(name, body)
    return {"schema": spec.schema, "schema_version": spec.current, **body}


def writer_contract(name: str, body: Mapping[str, Any]) -> Contract:
    """Contract of a document to write, whose body carries no schema fields of its own."""
    if "schema" in body or "schema_version" in body:
        fields = ", ".join(sorted({"schema", "schema_version"} & set(body)))
        raise ValueError(f"{name} body cannot replace {fields}")
    return _contract(name)


def canonical_digest(value: Any) -> str:
    """SHA-256 digest of a value in canonical JSON."""
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + sha256(raw).hexdigest()


def validate_document(document: Any, name: str) -> int:
    """Check the schema of a document and return its schema version."""
    if not isinstance(document, Mapping):
        raise ContractVersionError(f"{name} document must be an object")
    spec = _contract(name)
    schema = document.get("schema")
    if schema != spec.schema:
        raise ContractVersionError(f"{name} schema is {schema!r}, expected {spec.schema!r}")

    if "schema_version" not in document:
        raise ContractVersionError(f"{name} document has no schema_version")
    version = document["schema_version"]
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        raise ContractVersionError(f"{name} schema_version must be a nonnegative integer")
    if version not in spec.reads():
        relation = "newer than" if version > spec.current else "not readable by"
        readable = ", ".join(str(number) for number in spec.reads())
        raise ContractVersionError(
            f"{name} schema version {version} is {relation} this build "
            f"(writes {spec.current}, reads {readable})"
            if spec.older
            else f"{name} schema version {version} is {relation} this build "
            f"(writes and reads {spec.current})"
        )
    return version


def validate_any_document(document: Any, names: tuple[str, ...]) -> tuple[str, int]:
    """Check a document against the contract of its schema and return the name and version."""
    if not names:
        raise ValueError("at least one contract name is required")
    if not isinstance(document, Mapping):
        raise ContractVersionError("document must be an object")
    schema = document.get("schema")
    for name in names:
        if _contract(name).schema == schema:
            return name, validate_document(document, name)
    expected = ", ".join(_contract(name).schema for name in names)
    raise ContractVersionError(f"schema is {schema!r}, expected one of {expected}")


def validate_jsonl_row(row: Any, *names: str) -> tuple[str, int]:
    """Check a JSONL row, or its `meta` header, and return the contract name and version."""
    if not isinstance(row, Mapping):
        raise ContractVersionError("JSONL row must be an object")
    document = row.get("meta") if isinstance(row.get("meta"), Mapping) else row
    return validate_any_document(document, tuple(names))


def read_jsonl(path: Path, *names: str) -> list[dict[str, Any]]:
    """Rows of a JSONL file, each checked against the contracts."""
    rows: list[dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            validate_jsonl_row(row, *names)
        except (json.JSONDecodeError, ContractVersionError) as exc:
            raise ContractVersionError(f"{path}:{line_number}: {exc}") from exc
        rows.append(dict(row))
    return rows


def read_json(path: Path, name: str) -> dict[str, Any]:
    """JSON document of a file, checked against its contract."""
    try:
        document = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ContractVersionError(f"{path}: malformed JSON: {exc}") from exc
    validate_document(document, name)
    return dict(document)


def manifest() -> dict[str, Any]:
    """Manifest of every contract with the versions that this build writes and reads."""
    rows = {
        name: {
            "schema": spec.schema,
            "write": spec.current,
            "read": list(spec.reads()),
        }
        for name, spec in sorted(CONTRACTS.items())
    }
    return versioned(CLI, {"contracts": rows})


def _contract(name: str) -> Contract:
    try:
        return CONTRACTS[name]
    except KeyError as exc:
        raise ValueError(f"unknown interface contract {name!r}") from exc
