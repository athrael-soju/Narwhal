"""Version persisted documents and machine-readable operator interfaces."""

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
DEPLOYMENT_RUN = "deployment_run"
DEPLOYMENT_STATUS = "deployment_status"
TRIAL = "trial"
RELEASE_MANIFEST = "release_manifest"

# The API group of the `NarwhalFleet` resource, and of every Kubernetes label, annotation,
# condition type, scheduling gate and Lease name that Narwhal writes. It is a placeholder under
# `example.com`, which RFC 2606 reserves. It becomes a registered project domain before the
# resource reaches `v1beta1`. docs/deploy/API-Group.md gives the steps to change it.
API_GROUP = "narwhal.example.com"


@dataclass(frozen=True)
class Contract:
    """One interface's written and accepted versions."""

    schema: str
    current: int = 1
    # Earlier versions that a reader accepts and migrates. Writers emit only `current`.
    older: tuple[int, ...] = ()

    def reads(self) -> tuple[int, ...]:
        return (*self.older, self.current)


CONTRACTS: dict[str, Contract] = {
    FLEET: Contract("narwhal.fleet", 2),
    EFFECTIVE_CONFIG: Contract("narwhal.effective-config", 2),
    PROFILES: Contract("narwhal.profiles"),
    # Version 2 is the handoff that a primary signs under the control token. A version 1 primary
    # signs none, so no standby of version 2 can shadow it.
    HANDOFF: Contract("narwhal.handoff", 2),
    LEASE: Contract("narwhal.router-lease"),
    # The state file of `narwhal-witness`, the lease of a router pair on SSH hosts.
    WITNESS: Contract("narwhal.witness-lease"),
    LIFECYCLE: Contract("narwhal.lifecycle"),
    MEMBERSHIP: Contract("narwhal.membership"),
    JOURNAL: Contract("narwhal.journal"),
    STATE: Contract("narwhal.state"),
    # Version 4 adds the `origin` label to `narwhal_slo_seconds`.
    METRICS: Contract("narwhal.metrics", 4),
    ATTESTATION: Contract("narwhal.attestation"),
    CLI: Contract("narwhal.contract-manifest"),
    COMMAND_RESULT: Contract("narwhal.command-result"),
    DIAGNOSTIC_BUNDLE: Contract("narwhal.diagnostic-bundle"),
    # Version 3 keys the digests of inputs and outputs. A reader keys a version 2 record on read.
    # Version 4 adds the `reused` field of each stage. It reads as null from an older record.
    # Version 5 adds the `job_uids` field of each stage. It reads as empty from an older record.
    # Version 6 makes the topology a `discover` output, its `topology` product. The input digests
    # of a version 5 record differ, so its discover stage and every later stage run again.
    # Version 7 replaces the package and install stages of the SSH target with images. No build
    # reads an older record.
    DEPLOYMENT_RUN: Contract("narwhal.deployment-run", 7),
    DEPLOYMENT_STATUS: Contract("narwhal.deployment-status"),
    TRIAL: Contract("narwhal.capacity-trial"),
    # The images and charts one release pins, which a fleet pins in spec.release.
    RELEASE_MANIFEST: Contract("narwhal.release-manifest"),
}


class ContractVersionError(ValueError):
    """A document violates the declared interface contract."""


def current(name: str) -> int:
    """Return the version new writers must emit for `name`."""
    return _contract(name).current


def versioned(name: str, body: Mapping[str, Any]) -> dict[str, Any]:
    """Prefix a document or row with its schema identity and current version."""
    spec = writer_contract(name, body)
    return {"schema": spec.schema, "schema_version": spec.current, **body}


def writer_contract(name: str, body: Mapping[str, Any]) -> Contract:
    """Return the contract that `name` writes `body` under. The body cannot set schema fields."""
    if "schema" in body or "schema_version" in body:
        fields = ", ".join(sorted({"schema", "schema_version"} & set(body)))
        raise ValueError(f"{name} body cannot replace {fields}")
    return _contract(name)


def canonical_digest(value: Any) -> str:
    """Return the SHA-256 digest of `value` serialized as sorted, compact JSON."""
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + sha256(raw).hexdigest()


def validate_document(document: Any, name: str) -> int:
    """Validate one document and return the version its reader observed."""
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
    """Validate a row accepted under one of several related contracts."""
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
    """Validate a JSONL metadata or data row under the allowed contracts."""
    if not isinstance(row, Mapping):
        raise ContractVersionError("JSONL row must be an object")
    document = row.get("meta") if isinstance(row.get("meta"), Mapping) else row
    return validate_any_document(document, tuple(names))


def read_jsonl(path: Path, *names: str) -> list[dict[str, Any]]:
    """Read JSONL and reject malformed or incompatible rows with a line number."""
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
    """Read one JSON object and enforce its interface version."""
    try:
        document = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ContractVersionError(f"{path}: malformed JSON: {exc}") from exc
    validate_document(document, name)
    return dict(document)


def manifest() -> dict[str, Any]:
    """Return the machine-readable contract registry exposed by the CLI."""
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
