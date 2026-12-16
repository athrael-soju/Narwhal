"""Engine attestation documents, identity reads and verification."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import math
import re
import secrets
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, cast
from urllib.parse import urlsplit

import httpx

from ..backends import DEFAULT_BACKEND
from ..backends import load as load_backend
from ..config import EngineContract, EngineSpec, FleetConfig
from ..config.model import CONTRACT_INT_FIELDS, CONTRACT_LAYOUT_FLAGS
from ..contracts import (
    ATTESTATION,
    ContractVersionError,
    canonical_digest,
    current,
    validate_document,
    versioned,
)
from ..runtime.control_token import token_problem
from .wire import local_resource_failure

ATTESTATION_PATH = "/v1/attestation"
PROCESS_PATH = "/v1/process"
RESIDENCY_PATH = "/v1/residency"
HCA_PATH = "/v1/hca"
EVIDENCE_PATH = "/v1/pod-evidence"
ENGINE_METRICS_PATH = "/v1/engine-metrics"
NONCE = re.compile(r"[0-9a-f]{32,128}")
SIGNATURE_FIELDS = ("nonce", "attestation_url", "engine_url", "hmac_sha256")


@dataclass(frozen=True)
class EngineIdentity:
    """Version and process start time of a running engine."""

    version: str
    process_start_time_seconds: float


class EngineIdentityReader(ABC):
    """Reader of the version and process start of an engine backend."""

    reports_process_start: ClassVar[bool] = True
    contract_fields: ClassVar[frozenset[str] | None] = None
    sequence_flag: ClassVar[str | None] = None
    identity_needs_key: ClassVar[bool] = False

    @abstractmethod
    async def version(
        self, client: httpx.AsyncClient, base: str, headers: Mapping[str, str] | None = None
    ) -> str:
        """Version reported by the engine."""
        ...

    @abstractmethod
    async def read(
        self,
        client: httpx.AsyncClient,
        base: str,
        headers: Mapping[str, str] | None = None,
        *,
        process_start: float | None = None,
    ) -> EngineIdentity:
        """Identity of the running engine."""
        ...

    async def process_start(self, client: httpx.AsyncClient, base: str) -> float:
        """Process start time reported by the engine."""
        return (await self.read(client, base)).process_start_time_seconds

    def sequence_limit(self, attestation: Any) -> int | None:
        """Sequence length limit in the attested launch arguments."""
        if self.sequence_flag is None:
            return None
        value = attested_option(attestation, self.sequence_flag)
        if value is not None and value.isdigit() and int(value) > 0:
            return int(value)
        return None

    @abstractmethod
    def kv_lease(self, attestation: Any) -> int | None:
        """KV lease in seconds from the attested launch."""
        ...


class HostStartReader(EngineIdentityReader):
    """Identity reader for an engine whose process start is read on its host."""

    reports_process_start: ClassVar[bool] = False
    engine_name: ClassVar[str]

    async def read(
        self,
        client: httpx.AsyncClient,
        base: str,
        headers: Mapping[str, str] | None = None,
        *,
        process_start: float | None = None,
    ) -> EngineIdentity:
        """Identity of the running engine, with the process start read on its host."""
        if process_start is None:
            raise ValueError(
                f"{self.engine_name} publishes no process start; read it on the engine host"
            )
        return EngineIdentity(await self.version(client, base, headers), process_start)


def string_field(payload: Any, key: str, path: str) -> str:
    """Nonempty string field of a JSON reply."""
    value = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path} returned no {key}")
    return value.strip()


async def read_string(
    client: httpx.AsyncClient,
    base: str,
    path: str,
    key: str,
    headers: Mapping[str, str] | None = None,
) -> str:
    """Nonempty string field read from an engine path."""
    response = await client.get(f"{base.rstrip('/')}{path}", headers=headers)
    response.raise_for_status()
    return string_field(response.json(), key, path)


@dataclass(frozen=True)
class AttestationDocument:
    """Engine contract with the source of each field and the launch record."""

    contract: EngineContract
    sources: dict[str, str]
    launch: dict[str, Any] | None = None

    @classmethod
    def load(cls, path: str | Path) -> AttestationDocument:
        """Load and validate an attestation document from a file."""
        raw = json.loads(Path(path).read_text())
        if not isinstance(raw, dict):
            raise ValueError("attestation document must be an object")
        try:
            validate_document(raw, ATTESTATION)
        except ContractVersionError as exc:
            raise ValueError(str(exc)) from exc
        unknown = sorted(set(raw) - {"schema", "schema_version", "contract", "sources", "launch"})
        if unknown:
            raise ValueError(f"unknown attestation field(s): {', '.join(unknown)}")
        contract = read_contract(raw.get("contract"))
        if not isinstance(raw.get("sources"), dict):
            raise ValueError("attestation sources must be an object")
        sources = _read_sources(raw["sources"], contract)
        launch = raw.get("launch")
        if launch is not None and not isinstance(launch, dict):
            raise ValueError("attestation launch must be an object")
        return cls(contract=contract, sources=sources, launch=launch)


def read_contract(raw: Any, label: str = "attestation contract") -> EngineContract:
    """Engine contract read from its fields, checked for type and completeness."""
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object")
    defaults = EngineContract().fields()
    unknown = sorted(set(raw) - set(defaults))
    if unknown:
        raise ValueError(f"unknown {label} field(s): {', '.join(unknown)}")

    bool_fields = (*CONTRACT_LAYOUT_FLAGS, "enforce_handshake_compat")
    for name in bool_fields:
        value = raw.get(name, defaults[name])
        if value is not None and not isinstance(value, bool):
            raise ValueError(f"contract.{name} must be a boolean or null")
    for name in CONTRACT_INT_FIELDS:
        value = raw.get(name, defaults[name])
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"contract.{name} must be a nonnegative integer")
    for name in set(defaults) - set(bool_fields) - set(CONTRACT_INT_FIELDS):
        value = raw.get(name, defaults[name])
        if not isinstance(value, str):
            raise ValueError(f"contract.{name} must be a string")

    values = defaults | raw
    contract = EngineContract(
        engine_version=cast(str, values["engine_version"]),
        image_digest=cast(str, values["image_digest"]),
        transfer_version=cast(str, values["transfer_version"]),
        connector_version=cast(int, values["connector_version"]),
        model_architecture=cast(str, values["model_architecture"]),
        model_dtype=cast(str, values["model_dtype"]),
        kv_heads=cast(int, values["kv_heads"]),
        head_size=cast(int, values["head_size"]),
        hidden_layers=cast(int, values["hidden_layers"]),
        attention_backend=cast(str, values["attention_backend"]),
        kv_cache_dtype=cast(str, values["kv_cache_dtype"]),
        cross_layers_blocks=cast(bool | None, values["cross_layers_blocks"]),
        hybrid_kv_cache_manager=cast(bool | None, values["hybrid_kv_cache_manager"]),
        connector=cast(str, values["connector"]),
        kv_role=cast(str, values["kv_role"]),
        transfer_mode=cast(str, values["transfer_mode"]),
        speculative_config=cast(str, values["speculative_config"]),
        enforce_handshake_compat=cast(bool | None, values["enforce_handshake_compat"]),
    )
    if not contract.engine_version:
        raise ValueError("contract.engine_version is required")
    if not contract.connector:
        raise ValueError("contract.connector is required")
    if contract.enforce_handshake_compat is False:
        raise ValueError("contract.enforce_handshake_compat must stay true")
    if contract.image_digest and not re.fullmatch(r"sha256:[0-9a-f]{64}", contract.image_digest):
        raise ValueError("contract.image_digest must be an immutable sha256 digest")
    return contract


def _read_sources(raw: Any, contract: EngineContract) -> dict[str, str]:
    if not isinstance(raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in raw.items()
    ):
        raise ValueError("attestation sources must map field names to nonempty strings")
    unknown_sources = sorted(set(raw) - set(contract.fields()))
    if unknown_sources:
        raise ValueError(f"sources name unknown contract field(s): {', '.join(unknown_sources)}")
    missing_sources = sorted(_populated_fields(contract) - set(raw))
    if missing_sources:
        raise ValueError(f"sources missing contract field(s): {', '.join(missing_sources)}")
    return dict(raw)


def _populated_fields(contract: EngineContract) -> set[str]:
    return {
        name
        for name, value in contract.fields().items()
        if isinstance(value, bool) or (value is not None and value != "" and value != 0)
    }


async def fetch_engine_identity(
    engine_base: str,
    *,
    timeout_s: float = 5.0,
    transport: httpx.AsyncBaseTransport | None = None,
    headers: Mapping[str, str] | None = None,
    reader: EngineIdentityReader | None = None,
    attestation_url: str | None = None,
    process: Callable[[], float] | None = None,
    event_hooks: Mapping[str, list[Callable[[httpx.Request], Awaitable[None]]]] | None = None,
) -> EngineIdentity:
    """Identity of the engine at a URL, with a process start from its host or sidecar."""
    if reader is None:
        reader = load_backend(DEFAULT_BACKEND).identity
    start = None
    if not reader.reports_process_start:
        if process is not None:
            start = await asyncio.to_thread(process)
        elif attestation_url:
            start = await read_process_start(
                attestation_url, timeout_s=timeout_s, transport=transport
            )
        else:
            raise ValueError("the engine publishes no process start; read it through its sidecar")
    async with httpx.AsyncClient(
        timeout=timeout_s, transport=transport, headers=headers, event_hooks=event_hooks
    ) as client:
        return await reader.read(client, engine_base, process_start=start)


async def fetch_spec_identity(
    cfg: FleetConfig,
    spec: EngineSpec,
    *,
    timeout_s: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    headers: dict[str, str] | None = None,
    event_hooks: Mapping[str, list[Callable[[httpx.Request], Awaitable[None]]]] | None = None,
) -> EngineIdentity:
    """Identity of a configured engine."""
    return await fetch_engine_identity(
        spec.url,
        timeout_s=cfg.health_timeout_s if timeout_s is None else timeout_s,
        transport=transport,
        headers=cfg.engine_headers() if headers is None else headers,
        reader=load_backend(cfg.backend).identity,
        attestation_url=spec.attestation_url,
        event_hooks=event_hooks,
    )


@dataclass(frozen=True)
class AttestedIdentity:
    """Engine identity with its attestation payload and the verification failures."""

    identity: EngineIdentity
    payload: Any
    failures: tuple[str, ...]


IdentityRead = Callable[..., Awaitable[EngineIdentity]]


def read_attestation_key(path: Path | None) -> bytes:
    """Attestation key of a fleet, read from its file and checked for strength."""
    if path is None:
        raise ValueError(
            "engine.attestation_key_path is not set; the router verifies each attestation "
            "with the fleet's attestation key"
        )
    key = path.read_text().strip()
    if not key:
        raise ValueError(f"attestation key file {path} is empty")
    if problem := token_problem(key, f"attestation key file {path}"):
        raise ValueError(problem)
    return key.encode()


_KEYS: dict[Path, bytes] = {}


def fleet_attestation_key(path: Path | None) -> bytes:
    """Attestation key read from its file, or the last cached key if the router is out of FDs."""
    # A key rotated while FDs are exhausted takes effect once descriptors free up again.
    try:
        key = read_attestation_key(path)
    except OSError as exc:
        if path is not None and path in _KEYS and local_resource_failure(exc):
            return _KEYS[path]
        raise
    if path is not None:
        _KEYS[path] = key
    return key


def new_nonce() -> str:
    """Fresh nonce that a router sends with one attestation read."""
    return secrets.token_hex(32)


async def read_attestation(
    spec: EngineSpec,
    *,
    timeout_s: float,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
    nonce: str | None = None,
) -> Any:
    """Attestation payload served by the sidecar of an engine, signed over a nonce when given."""
    if not spec.attestation_url:
        raise ValueError(f"{spec.iid}: attestation_url is not configured")
    params = {"nonce": nonce} if nonce is not None else None
    if client is None:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as owned:
            response = await owned.get(spec.attestation_url, params=params)
    else:
        response = await client.get(spec.attestation_url, params=params)
    response.raise_for_status()
    return response.json()


async def attest_identity(
    cfg: FleetConfig,
    spec: EngineSpec,
    payload: Any,
    *,
    timeout_s: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    headers: Mapping[str, str] | None = None,
    trusted_start: float | None = None,
    identify: IdentityRead | None = None,
    nonce: str | None = None,
    alternate: EngineContract | None = None,
) -> AttestedIdentity:
    """Verify an attestation payload against the fleet contract and the live engine.

    With a nonce, the payload must also carry a signature over that nonce and the engine's
    attestation URL under the fleet's attestation key. An engine that guards its version
    receives the engine key only after every check of the payload passes. With an alternate
    contract, a payload that attests that contract passes as well.
    """
    contract = cfg.engine_contract
    if contract is None:
        raise ValueError("attestation requires an engine contract")
    signed = [] if nonce is None else signature_failures(cfg, spec, payload, nonce)
    timeout = cfg.health_timeout_s if timeout_s is None else timeout_s
    read = fetch_spec_identity if identify is None else identify
    reader = load_backend(cfg.backend).identity
    keyed = dict(cfg.engine_headers() if headers is None else headers)
    if not (reader.identity_needs_key and keyed):
        identity = await read(cfg, spec, timeout_s=timeout, transport=transport, headers={})
        failures = verify_attestation(payload, contract, identity, alternate=alternate)
        return AttestedIdentity(identity, payload, tuple(signed + failures))
    if reader.reports_process_start or not spec.attestation_url:
        raise ValueError("an engine that guards its version must have a sidecar process start")
    start = await read_process_start(spec.attestation_url, timeout_s=timeout, transport=transport)
    engine = payload.get("engine") if isinstance(payload, dict) else None
    attested = engine.get("version") if isinstance(engine, dict) else None
    claimed = EngineIdentity(attested if isinstance(attested, str) else "", start)
    failures = signed + verify_attestation(payload, contract, claimed, alternate=alternate)
    if trusted_start is not None and start != trusted_start:
        failures.append(
            f"engine process started at {start}, not at the {trusted_start} it was trusted for"
        )
    if failures:
        return AttestedIdentity(claimed, payload, tuple(failures))
    identity = await read(cfg, spec, timeout_s=timeout, transport=transport, headers=keyed)
    return AttestedIdentity(
        identity,
        payload,
        tuple(verify_attestation(payload, contract, identity, alternate=alternate)),
    )


async def attest_spec(
    cfg: FleetConfig,
    spec: EngineSpec,
    *,
    timeout_s: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    headers: Mapping[str, str] | None = None,
    trusted_start: float | None = None,
    identify: IdentityRead | None = None,
    signed: bool = False,
    alternate: EngineContract | None = None,
) -> AttestedIdentity:
    """Read and verify the attestation of a configured engine.

    A reader whose fleet names an attestation key that is present reads over a fresh nonce
    and verifies the signature. Without the key, the signature is not checked, unless the
    caller requires a signed read, which then fails.
    """
    timeout = cfg.health_timeout_s if timeout_s is None else timeout_s
    path = cfg.attestation_key_path
    keyed = path is not None and path.exists()
    if signed and not keyed:
        raise ValueError(
            f"{spec.iid}: the attestation key file {path} is missing, so the attestation "
            "cannot be verified"
        )
    nonce = new_nonce() if keyed else None
    payload = await read_attestation(spec, timeout_s=timeout, transport=transport, nonce=nonce)
    return await attest_identity(
        cfg,
        spec,
        payload,
        timeout_s=timeout,
        transport=transport,
        headers=headers,
        trusted_start=trusted_start,
        identify=identify,
        nonce=nonce,
        alternate=alternate,
    )


async def read_process_start_of(
    cfg: FleetConfig,
    spec: EngineSpec,
    *,
    timeout_s: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    identify: IdentityRead | None = None,
) -> float:
    """Process start time of a configured engine, from the engine or its sidecar."""
    timeout = cfg.health_timeout_s if timeout_s is None else timeout_s
    if not load_backend(cfg.backend).identity.reports_process_start:
        if not spec.attestation_url:
            raise ValueError(f"{spec.iid}: attestation_url is not configured")
        return await read_process_start(
            spec.attestation_url, timeout_s=timeout, transport=transport
        )
    read = fetch_spec_identity if identify is None else identify
    identity = await read(cfg, spec, timeout_s=timeout, transport=transport, headers={})
    return identity.process_start_time_seconds


async def process_start_over(
    client: httpx.AsyncClient, cfg: FleetConfig, spec: EngineSpec
) -> float:
    """Process start time of a configured engine, read over an open client."""
    reader = load_backend(cfg.backend).identity
    if reader.reports_process_start:
        return await reader.process_start(client, spec.url)
    if not spec.attestation_url:
        raise ValueError(f"{spec.iid}: attestation_url is not configured")
    return await read_process_start(spec.attestation_url, client=client)


async def read_process_start(
    attestation_url: str,
    *,
    timeout_s: float = 5.0,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
) -> float:
    """Process start time served by a sidecar."""
    url = httpx.URL(attestation_url).copy_with(path=PROCESS_PATH, query=None)
    if client is None:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as owned:
            response = await owned.get(url)
    else:
        response = await client.get(url)
    response.raise_for_status()
    value = response.json().get("process_start_time_seconds")
    if not isinstance(value, int | float) or isinstance(value, bool) or not math.isfinite(value):
        raise ValueError(f"{url} returned no process start time")
    return float(value)


async def read_hca_counters(
    attestation_url: str,
    *,
    timeout_s: float = 5.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any] | None:
    """HCA counters served by a sidecar, or None when the engine sends KV through no HCA port."""
    url = httpx.URL(attestation_url).copy_with(path=HCA_PATH, query=None)
    async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
        response = await client.get(url)
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        detail: Any = ""
        with contextlib.suppress(ValueError):
            detail = response.json()
        detail = detail.get("detail", "") if isinstance(detail, dict) else ""
        raise ValueError(
            f"{url} returned HTTP {response.status_code}" + (f": {detail}" if detail else "")
        )
    payload = response.json()
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("device"), str)
        or type(payload.get("port")) is not int
        or not isinstance(payload.get("boot_id"), str)
        or not payload["boot_id"]
        or ("host" in payload and (not isinstance(payload["host"], str) or not payload["host"]))
        or ("counter_missing" in payload and payload["counter_missing"] is not True)
        or not (
            (type(payload.get("port_xmit_data")) is int and payload["port_xmit_data"] >= 0)
            or (
                "port_xmit_data" in payload
                and payload["port_xmit_data"] is None
                and isinstance(payload.get("counter_error"), str)
                and payload["counter_error"]
            )
        )
    ):
        raise ValueError(f"{url} returned no HCA counters")
    return payload


def attested_launch(payload: Any) -> dict[str, Any]:
    """Launch record in an attestation payload."""
    launch = payload.get("launch") if isinstance(payload, dict) else None
    return launch if isinstance(launch, dict) else {}


MODEL_IDENTITY_FIELDS = ("model_config_sha256", "model_tree_sha256", "model_sha256")


def model_identity(launch: Mapping[str, Any]) -> dict[str, Any]:
    """Model digests in a launch record."""
    return {name: launch.get(name) for name in MODEL_IDENTITY_FIELDS}


def model_disagreement(models: Mapping[str, Mapping[str, Any]]) -> str:
    """Description of the first model digest that differs between engines, or an empty string."""
    for name in MODEL_IDENTITY_FIELDS:
        values: dict[Any, list[str]] = {}
        for iid, model in sorted(models.items()):
            values.setdefault(model.get(name), []).append(iid)
        if len(values) > 1:
            listed = "; ".join(f"{value!r} from {', '.join(ids)}" for value, ids in values.items())
            return f"launch.{name} differs: {listed}"
    return ""


def attested_option(payload: Any, name: str) -> str | None:
    """Value of a launch argument in an attestation payload."""
    args = attested_launch(payload).get("args")
    if not isinstance(args, list):
        return None
    for index, arg in enumerate(args):
        if not isinstance(arg, str):
            continue
        flag, equals, value = arg.partition("=")
        if flag != name:
            continue
        if not equals:
            value = args[index + 1] if index + 1 < len(args) else ""
        return value if isinstance(value, str) else None
    return None


async def attested_launches(
    specs: list[EngineSpec],
    *,
    timeout_s: float,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, dict[str, Any]]:
    """Launch record of each engine, read from its sidecar."""
    launches: dict[str, dict[str, Any]] = {}
    async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
        for spec in specs:
            if not spec.attestation_url:
                raise ValueError(f"{spec.iid} has no attestation URL for its launch record")
            response = await client.get(spec.attestation_url)
            response.raise_for_status()
            launch = response.json().get("launch")
            launches[spec.iid] = launch if isinstance(launch, dict) else {}
    return launches


def make_attestation(
    document: AttestationDocument,
    identity: EngineIdentity,
) -> dict[str, Any]:
    """Attestation payload for a document and a live engine identity."""
    payload: dict[str, Any] = versioned(
        ATTESTATION,
        {
            "contract": document.contract.fields(),
            "sources": dict(sorted(document.sources.items())),
            "engine": {
                "version": identity.version,
                "process_start_time_seconds": identity.process_start_time_seconds,
            },
        },
    )
    if document.launch is not None:
        payload["launch"] = document.launch
        payload["launch_digest"] = launch_digest(document.contract.fields(), document.launch)
    payload["attestation_digest"] = _payload_digest(payload)
    return payload


def normalize_url(url: str) -> str:
    """Normalized URL that a launch plan stores, or the original URL when it does not parse."""
    try:
        return urlsplit(url).geturl()
    except ValueError:
        return url


def _signed_message(digest: str, nonce: str | None, attestation_url: str, engine_url: str) -> bytes:
    body = {
        "purpose": "narwhal.attestation",
        "attestation_digest": digest,
        "nonce": nonce,
        "attestation_url": attestation_url,
        "engine_url": engine_url,
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def sign_attestation(
    payload: dict[str, Any], key: bytes, nonce: str | None, attestation_url: str, engine_url: str
) -> dict[str, Any]:
    """Attestation payload with its signature over the nonce, the sidecar's URL and the engine's."""
    engine_url = engine_url.rstrip("/")
    message = _signed_message(payload["attestation_digest"], nonce, attestation_url, engine_url)
    mac = hmac.new(key, message, hashlib.sha256).hexdigest()
    signature = {
        "nonce": nonce,
        "attestation_url": attestation_url,
        "engine_url": engine_url,
        "hmac_sha256": mac,
    }
    return {**payload, "signature": signature}


def signature_failures(cfg: FleetConfig, spec: EngineSpec, payload: Any, nonce: str) -> list[str]:
    """Failures of an attestation's signature against the fleet key, a nonce and the engine."""
    signature = payload.get("signature") if isinstance(payload, dict) else None
    if signature is None:
        version = payload.get("schema_version") if isinstance(payload, dict) else None
        return [
            f"attestation is unsigned (schema_version {version}); the router accepts only "
            f"version {current(ATTESTATION)} attestations that the sidecar signs with the "
            "fleet's attestation key"
        ]
    if (
        not isinstance(signature, dict)
        or set(signature) != set(SIGNATURE_FIELDS)
        or not isinstance(signature["nonce"], str | None)
        or not isinstance(signature["attestation_url"], str)
        or not isinstance(signature["engine_url"], str)
        or not isinstance(signature["hmac_sha256"], str)
    ):
        return [f"attestation signature must hold {', '.join(SIGNATURE_FIELDS)}"]
    failures = []
    if signature["nonce"] != nonce:
        failures.append("attestation is signed over another nonce than the router sent")
    # Deployment-managed sidecars sign normalized URLs. Manually started sidecars may sign the
    # original URLs of the fleet file.
    if signature["attestation_url"] not in (
        spec.attestation_url,
        normalize_url(spec.attestation_url),
    ):
        failures.append(
            f"attestation is signed for {signature['attestation_url']}, not for "
            f"{spec.attestation_url}"
        )
    engine_url = spec.url.rstrip("/")
    if signature["engine_url"] not in (engine_url, normalize_url(spec.url).rstrip("/")):
        failures.append(
            f"attestation is signed for the engine at {signature['engine_url']}, not for "
            f"{engine_url}"
        )
    try:
        key = fleet_attestation_key(cfg.attestation_key_path)
    except (OSError, ValueError) as exc:
        return [*failures, f"attestation key unreadable: {exc}"]
    digest = payload.get("attestation_digest")
    message = _signed_message(
        digest if isinstance(digest, str) else "",
        nonce,
        signature["attestation_url"],
        signature["engine_url"],
    )
    expected = hmac.new(key, message, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature["hmac_sha256"].encode(), expected.encode()):
        failures.append("attestation signature does not verify with the fleet's attestation key")
    return failures


def launch_digest(contract: dict[str, Any], launch: dict[str, Any]) -> str:
    """Digest that binds a launch record to its contract."""
    return canonical_digest({"contract": contract, "launch": launch})


def verify_attestation(
    payload: Any,
    declared: EngineContract,
    live: EngineIdentity,
    *,
    alternate: EngineContract | None = None,
) -> list[str]:
    """Failures of an attestation payload against its accepted contracts and the live engine."""
    if not isinstance(payload, dict):
        return ["response is not an object"]
    failures: list[str] = []
    expected_keys = {
        "schema",
        "schema_version",
        "contract",
        "sources",
        "engine",
        "attestation_digest",
    }
    unknown = sorted(set(payload) - expected_keys - {"launch", "launch_digest", "signature"})
    missing = sorted(expected_keys - set(payload))
    if unknown:
        failures.append(f"unknown response field(s): {', '.join(unknown)}")
    if missing:
        failures.append(f"missing response field(s): {', '.join(missing)}")
    if ("launch" in payload) != ("launch_digest" in payload):
        failures.append("launch and launch_digest must appear together")
    if failures:
        return failures
    if "launch" in payload and (
        not isinstance(payload["launch"], dict)
        or not isinstance(payload["contract"], dict)
        or payload["launch_digest"] != launch_digest(payload["contract"], payload["launch"])
    ):
        failures.append("launch_digest does not match the launch evidence")
    try:
        validate_document(payload, ATTESTATION)
    except ContractVersionError as exc:
        failures.append(str(exc))
    digest = payload.get("attestation_digest")
    if not isinstance(digest, str) or digest != _payload_digest(payload):
        failures.append("attestation_digest does not match the response")
    try:
        document = _document_from_response(payload)
    except ValueError as exc:
        failures.append(str(exc))
        return failures
    failures.extend(_contract_failures(document.contract, declared, alternate))

    engine = payload.get("engine")
    if not isinstance(engine, dict):
        failures.append("engine identity is not an object")
        return failures
    version = engine.get("version")
    if version != live.version:
        failures.append(f"engine version is {version!r}, the live engine reports {live.version!r}")
    process_start = engine.get("process_start_time_seconds")
    if not isinstance(process_start, int | float) or isinstance(process_start, bool):
        failures.append("engine process_start_time_seconds is not a number")
    elif not math.isclose(
        float(process_start), live.process_start_time_seconds, rel_tol=0.0, abs_tol=1e-6
    ):
        failures.append(
            f"engine process started at {process_start}, the live engine reports "
            f"{live.process_start_time_seconds}"
        )
    return failures


def _contract_failures(
    observed: EngineContract, declared: EngineContract, alternate: EngineContract | None
) -> list[str]:
    """Fields that differ from the declared contract, or from the alternate when it differs less."""

    def against(expected: EngineContract) -> list[str]:
        seen = observed.fields()
        return [
            f"contract.{name} is {seen[name]!r}, expected {value!r}"
            for name, value in expected.fields().items()
            if seen[name] != value
        ]

    found = against(declared)
    if found and alternate is not None:
        other = against(alternate)
        if len(other) < len(found):
            return other
    return found


def attested_contract(payload: Any) -> EngineContract | None:
    """Engine contract that an attestation payload attests, or None when it has no valid one."""
    try:
        return read_contract(payload.get("contract") if isinstance(payload, dict) else None)
    except ValueError:
        return None


def _document_from_response(payload: dict[str, Any]) -> AttestationDocument:
    contract = read_contract(payload.get("contract"))
    return AttestationDocument(contract, _read_sources(payload.get("sources"), contract))


def _payload_digest(payload: dict[str, Any]) -> str:
    return canonical_digest(
        {k: v for k, v in payload.items() if k not in ("attestation_digest", "signature")}
    )
