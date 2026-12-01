from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import hmac
import json
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, cast
from uuid import uuid4

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response

from ..backends import DEFAULT_BACKEND
from ..backends import load as load_backend
from ..backends import names as backend_names
from ..cli_support import add_version_argument
from ..config import EngineContract, EngineSpec, FleetConfig
from ..config.model import CONTRACT_INT_FIELDS, CONTRACT_LAYOUT_FLAGS
from ..contracts import (
    ATTESTATION,
    ContractVersionError,
    canonical_digest,
    validate_document,
    versioned,
)
from ..observability import restarts
from ..observability.metrics.exposition import CONTENT_TYPE
from ..observability.restarts import render_restarts
from .host_process import process_clock
from .pod_identity import pod_clock, read_pod
from .residency import ResidencyIndex
from .residency_feed import ResidencyFeed
from .trust import connection_hooks

ATTESTATION_PATH = "/v1/attestation"
PROCESS_PATH = "/v1/process"
RESIDENCY_PATH = "/v1/residency"
HCA_PATH = "/v1/hca"
# A Kubernetes engine pod's records and published attestation. Its sidecar serves them to the
# gate Jobs, because the pod keeps them in an emptyDir that no Job mounts.
EVIDENCE_PATH = "/v1/pod-evidence"
# The engine's own metrics, which the sidecar reads with the engine's key where the engine
# guards its routes.
ENGINE_METRICS_PATH = "/v1/engine-metrics"
# The kernel's RDMA device tree, and the file that identifies the running host boot.
INFINIBAND = Path("/sys/class/infiniband")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
# Socket names inside the launch plan's cache-event directory. The launcher uses the same.
EVENTS_SOCKET = "events.sock"
REPLAY_SOCKET = "replay.sock"


@dataclass(frozen=True)
class EngineIdentity:
    version: str
    process_start_time_seconds: float


class EngineIdentityReader(ABC):
    # False when the engine publishes no process start. Its sidecar measures it on the host.
    reports_process_start: ClassVar[bool] = True
    # The contract fields that the backend attests. None means every field.
    contract_fields: ClassVar[frozenset[str] | None] = None
    # The launch flag that carries the sequence limit. None means the backend attests none.
    sequence_flag: ClassVar[str | None] = None
    # True when the engine serves its version only to a caller holding the engine credential.
    identity_needs_key: ClassVar[bool] = False

    @abstractmethod
    async def version(
        self, client: httpx.AsyncClient, base: str, headers: Mapping[str, str] | None = None
    ) -> str: ...

    @abstractmethod
    async def read(
        self,
        client: httpx.AsyncClient,
        base: str,
        headers: Mapping[str, str] | None = None,
        *,
        process_start: float | None = None,
    ) -> EngineIdentity: ...

    def sequence_limit(self, attestation: Any) -> int | None:
        if self.sequence_flag is None:
            return None
        value = attested_option(attestation, self.sequence_flag)
        if value is not None and value.isdigit() and int(value) > 0:
            return int(value)
        return None

    @abstractmethod
    def kv_lease(self, attestation: Any) -> int | None: ...


@dataclass(frozen=True)
class AttestationDocument:
    contract: EngineContract
    sources: dict[str, str]
    launch: dict[str, Any] | None = None

    @classmethod
    def load(cls, path: str | Path) -> AttestationDocument:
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
        contract = _read_contract(raw.get("contract"))
        if not isinstance(raw.get("sources"), dict):
            raise ValueError("attestation sources must be an object")
        sources = _read_sources(raw["sources"], contract)
        launch = raw.get("launch")
        if launch is not None and not isinstance(launch, dict):
            raise ValueError("attestation launch must be an object")
        return cls(contract=contract, sources=sources, launch=launch)


def _read_contract(raw: Any) -> EngineContract:
    if not isinstance(raw, dict):
        raise ValueError("attestation contract must be an object")
    defaults = EngineContract().fields()
    unknown = sorted(set(raw) - set(defaults))
    if unknown:
        raise ValueError(f"unknown attestation contract field(s): {', '.join(unknown)}")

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
    if reader is None:
        reader = load_backend(DEFAULT_BACKEND).identity
    start = None
    if not reader.reports_process_start:
        if process is not None:
            # A host process read can run docker, so it stays off the event loop.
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
    # None takes the health timeout and engine key headers of the fleet. {} sends no headers.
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
    """A live engine's identity and attestation, and why the attestation does not verify."""

    identity: EngineIdentity
    payload: Any
    failures: tuple[str, ...]


IdentityRead = Callable[..., Awaitable[EngineIdentity]]


async def read_attestation(
    spec: EngineSpec,
    *,
    timeout_s: float,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Any:
    """Read the attestation that the sidecar of `spec` serves, with no credential."""
    if not spec.attestation_url:
        raise ValueError(f"{spec.iid}: attestation_url is not configured")
    async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
        response = await client.get(spec.attestation_url)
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
) -> AttestedIdentity:
    """Read the live identity of `spec` and verify its attestation, `payload`, against it.

    The version and process start are read with no credential where the engine serves them
    without one. Otherwise the engine gets `headers`, the fleet's engine headers by default. The
    check holds when `payload` verifies against the contract and the sidecar's process start and,
    with `trusted_start`, that start is the one the caller trusted. `identify` reads the identity.
    Unreadable evidence raises `httpx.HTTPError` or `ValueError`.
    """
    contract = cfg.engine_contract
    if contract is None:
        raise ValueError("attestation requires an engine contract")
    timeout = cfg.health_timeout_s if timeout_s is None else timeout_s
    read = fetch_spec_identity if identify is None else identify
    reader = load_backend(cfg.backend).identity
    keyed = dict(cfg.engine_headers() if headers is None else headers)
    if not (reader.identity_needs_key and keyed):
        identity = await read(cfg, spec, timeout_s=timeout, transport=transport, headers={})
        return AttestedIdentity(
            identity, payload, tuple(verify_attestation(payload, contract, identity))
        )
    if reader.reports_process_start or not spec.attestation_url:
        raise ValueError("an engine that guards its version must have a sidecar process start")
    start = await read_process_start(spec.attestation_url, timeout_s=timeout, transport=transport)
    engine = payload.get("engine") if isinstance(payload, dict) else None
    attested = engine.get("version") if isinstance(engine, dict) else None
    claimed = EngineIdentity(attested if isinstance(attested, str) else "", start)
    failures = verify_attestation(payload, contract, claimed)
    if trusted_start is not None and start != trusted_start:
        failures.append(
            f"engine process started at {start}, not at the {trusted_start} it was trusted for"
        )
    if failures:
        return AttestedIdentity(claimed, payload, tuple(failures))
    identity = await read(cfg, spec, timeout_s=timeout, transport=transport, headers=keyed)
    return AttestedIdentity(
        identity, payload, tuple(verify_attestation(payload, contract, identity))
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
) -> AttestedIdentity:
    """Read `spec`'s attestation with no credential, then its identity as `attest_identity`."""
    timeout = cfg.health_timeout_s if timeout_s is None else timeout_s
    payload = await read_attestation(spec, timeout_s=timeout, transport=transport)
    return await attest_identity(
        cfg,
        spec,
        payload,
        timeout_s=timeout,
        transport=transport,
        headers=headers,
        trusted_start=trusted_start,
        identify=identify,
    )


async def read_process_start_of(
    cfg: FleetConfig,
    spec: EngineSpec,
    *,
    timeout_s: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    identify: IdentityRead | None = None,
) -> float:
    """Read the engine's live process start with no credential, from the engine or its sidecar.

    `identify` reads an engine that publishes its process start, as `fetch_spec_identity` does
    by default.
    """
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


async def read_process_start(
    attestation_url: str,
    *,
    timeout_s: float = 5.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> float:
    url = httpx.URL(attestation_url).copy_with(path=PROCESS_PATH, query=None)
    async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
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
    """Read the engine's HCA port counters from its sidecar, or None when it sends KV through none.

    A reading whose counter the sidecar could not read has a null `port_xmit_data` and its
    `counter_error`. It also has `counter_missing` true when the port has no counter file.
    """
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
    launch = payload.get("launch") if isinstance(payload, dict) else None
    return launch if isinstance(launch, dict) else {}


# The attested launch fields that must match across the fleet: the SHA-256 of the config.json
# of the checkpoint, the digest of every model file that the launch reads, and the SHA-256 of
# a model file that the launch names. A launch that names no model file attests no
# model_sha256, and the absent field compares as None. model_revision is a label, so the
# comparison leaves it out.
MODEL_IDENTITY_FIELDS = ("model_config_sha256", "model_tree_sha256", "model_sha256")


def model_identity(launch: Mapping[str, Any]) -> dict[str, Any]:
    return {name: launch.get(name) for name in MODEL_IDENTITY_FIELDS}


def model_disagreement(models: Mapping[str, Mapping[str, Any]]) -> str:
    """Name the first model identity field that differs across `models`, by engine, or ""."""
    for name in MODEL_IDENTITY_FIELDS:
        values: dict[Any, list[str]] = {}
        for iid, model in sorted(models.items()):
            values.setdefault(model.get(name), []).append(iid)
        if len(values) > 1:
            listed = "; ".join(f"{value!r} from {', '.join(ids)}" for value, ids in values.items())
            return f"launch.{name} differs: {listed}"
    return ""


def attested_option(payload: Any, name: str) -> str | None:
    # The first value of a launch flag, given as `name value` or `name=value`.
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
    # Each engine's attested launch record holds its handoff and role-switch settings.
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


def launch_digest(contract: dict[str, Any], launch: dict[str, Any]) -> str:
    return canonical_digest({"contract": contract, "launch": launch})


def verify_attestation(
    payload: Any,
    declared: EngineContract,
    live: EngineIdentity,
) -> list[str]:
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
    unknown = sorted(set(payload) - expected_keys - {"launch", "launch_digest"})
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
    for name, expected in declared.fields().items():
        observed = document.contract.fields()[name]
        if observed != expected:
            failures.append(f"contract.{name} is {observed!r}, expected {expected!r}")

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


@dataclass(frozen=True)
class HcaPort:
    """The RDMA device port that an engine sends its KV through, and the host it is on.

    `host` names the host of the engine where the deployment knows it, such as the node of a
    Kubernetes engine pod. The boot ID of the kernel tells apart engines that have no `host`.
    """

    device: str
    port: int
    host: str | None = None

    @classmethod
    def parse(cls, value: str) -> HcaPort:
        match = re.fullmatch(r"([A-Za-z0-9_.-]+):([1-9][0-9]{0,2})", value)
        if match is None:
            raise ValueError(f"an HCA port is DEVICE:PORT, such as mlx5_0:1, not {value!r}")
        return cls(match[1], int(match[2]))

    def counters(self) -> dict[str, Any]:
        """Return the port's transmit counter, the host's boot ID and its name when it has one.

        The counter is in the 4-octet words of the kernel. A counter that cannot be read leaves
        `port_xmit_data` null and names the reason in `counter_error`. A port without the counter
        file also sets `counter_missing`, as an RDMA device that a network namespace other than
        the host's sees has no port counters. The port and the host still tell which engines
        share the host.
        """
        boot_id = BOOT_ID.read_text().strip()
        if not boot_id:
            raise ValueError(f"{BOOT_ID} is empty")
        port = INFINIBAND / self.device / "ports" / str(self.port)
        counter = port / "counters/port_xmit_data"
        reading: dict[str, Any] = {"device": self.device, "port": self.port, "boot_id": boot_id}
        if self.host is not None:
            reading["host"] = self.host
        try:
            words = counter.read_text().strip()
        except OSError as exc:
            error = f"{counter}: {exc}"
            if port.is_dir() and not (port / "counters").exists():
                # No mount can show it: the sysfs of a host-network container is its node's.
                error += (
                    f". The kernel shows port {self.port} of {self.device} here without its "
                    "counters, as it does to every network namespace but its initial one, such "
                    "as a node that runs as a container on a shared kernel; the counter exists "
                    "only on the machine itself"
                )
            if port.is_dir() and isinstance(exc, FileNotFoundError):
                reading["counter_missing"] = True
            return {**reading, "port_xmit_data": None, "counter_error": error}
        if not words.isdigit():
            return {
                **reading,
                "port_xmit_data": None,
                "counter_error": f"{counter} holds no counter value",
            }
        return {**reading, "port_xmit_data": int(words)}


def _document_from_response(payload: dict[str, Any]) -> AttestationDocument:
    contract = _read_contract(payload.get("contract"))
    return AttestationDocument(contract, _read_sources(payload.get("sources"), contract))


def _payload_digest(payload: dict[str, Any]) -> str:
    return canonical_digest({k: v for k, v in payload.items() if k != "attestation_digest"})


def build_app(
    document: AttestationDocument,
    engine_base: str,
    bound_identity: EngineIdentity,
    *,
    timeout_s: float = 5.0,
    transport: httpx.AsyncBaseTransport | None = None,
    residency: ResidencyIndex | None = None,
    reader: EngineIdentityReader | None = None,
    process: Callable[[], float] | None = None,
    hca: HcaPort | None = None,
    supervised: Callable[[], dict[str, int]] | None = None,
    kubelet: Callable[[], dict[str, int]] | None = None,
    headers: Mapping[str, str] | None = None,
    evidence: Callable[[], dict[str, Any]] | None = None,
    metrics_path: str | None = None,
) -> FastAPI:
    """Return the sidecar app.

    `headers` is the engine's authorization header. It goes only to an engine that guards its
    routes, on a connection whose engine process start the sidecar found to be the bound one.
    With `evidence`, a pod's sidecar serves the pod's evidence on EVIDENCE_PATH to a caller that
    sends `headers` when the engine has a key. With `metrics_path`, it serves the engine's
    metrics from that route on ENGINE_METRICS_PATH.
    """
    app = FastAPI(title="narwhal-engine-attestation")
    # Each sidecar process serves its own epoch.
    epoch = uuid4().hex
    identity_reader = reader or load_backend(DEFAULT_BACKEND).identity
    guarded = identity_reader.identity_needs_key and bool(headers)

    def changed() -> HTTPException:
        return HTTPException(
            status_code=503, detail="engine process changed; restart the attestation sidecar"
        )

    async def bound_process() -> None:
        if process is None:
            raise ValueError("an engine that guards its routes needs a process clock")
        if await asyncio.to_thread(process) != bound_identity.process_start_time_seconds:
            raise changed()

    # Each connection that carries the key opens to the bound process.
    keyed_hooks = connection_hooks(bound_process)

    async def current_identity() -> EngineIdentity:
        keyed, clock, hooks = None, process, None
        try:
            if guarded:
                await bound_process()
                start = bound_identity.process_start_time_seconds
                keyed, clock, hooks = headers, lambda: start, keyed_hooks
            current = await fetch_engine_identity(
                engine_base,
                timeout_s=timeout_s,
                transport=transport,
                headers=keyed,
                reader=identity_reader,
                process=clock,
                event_hooks=hooks,
            )
        except (httpx.HTTPError, OSError, ValueError, subprocess.SubprocessError) as exc:
            raise HTTPException(
                status_code=503, detail=f"engine identity unreadable: {exc}"
            ) from exc
        if current != bound_identity:
            raise changed()
        return current

    @app.get("/health")
    async def health() -> dict[str, str]:
        await current_identity()
        return {"status": "ok"}

    if process is not None:

        @app.get(PROCESS_PATH)
        async def process_start() -> dict[str, float]:
            try:
                return {"process_start_time_seconds": await asyncio.to_thread(process)}
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise HTTPException(
                    status_code=503, detail=f"engine process unreadable: {exc}"
                ) from exc

    @app.get("/metrics", summary="The restart counts of this sidecar and its engine pod")
    async def metrics() -> Response:
        counts = await asyncio.to_thread(supervised) if supervised is not None else {}
        pod = await asyncio.to_thread(kubelet) if kubelet is not None else None
        text = "".join(line + "\n" for line in render_restarts(counts, pod))
        return Response(content=text, media_type=CONTENT_TYPE)

    if metrics_path is not None:

        @app.get(ENGINE_METRICS_PATH, summary="The engine's metrics, read with its key")
        async def engine_metrics() -> Response:
            try:
                if guarded:
                    await bound_process()
                async with httpx.AsyncClient(
                    timeout=timeout_s,
                    transport=transport,
                    headers=headers if guarded else None,
                    event_hooks=keyed_hooks if guarded else None,
                ) as client:
                    response = await client.get(engine_base.rstrip("/") + metrics_path)
            except (httpx.HTTPError, OSError, ValueError, subprocess.SubprocessError) as exc:
                raise HTTPException(
                    status_code=503, detail=f"engine metrics unreadable: {exc}"
                ) from exc
            if response.status_code != 200:
                raise HTTPException(
                    status_code=503, detail=f"engine metrics returned HTTP {response.status_code}"
                )
            media = response.headers.get("content-type", CONTENT_TYPE)
            return Response(content=response.content, media_type=media)

    @app.get(ATTESTATION_PATH)
    async def attestation() -> dict[str, Any]:
        identity = await current_identity()
        return make_attestation(document, identity)

    if evidence is not None:
        key = next((v for k, v in (headers or {}).items() if k.lower() == "authorization"), "")

        @app.get(EVIDENCE_PATH)
        async def pod_evidence(request: Request) -> dict[str, Any]:
            sent = request.headers.get("authorization", "").encode()
            if key and not hmac.compare_digest(sent, key.encode()):
                raise HTTPException(status_code=401, detail="send the engine's API key")
            try:
                return await asyncio.to_thread(evidence)
            except (OSError, ValueError) as exc:
                raise HTTPException(status_code=503, detail=f"evidence unreadable: {exc}") from exc

    @app.get(HCA_PATH)
    async def hca_counters() -> dict[str, Any]:
        await current_identity()
        if hca is None:
            raise HTTPException(status_code=404, detail="the engine sends KV through no HCA port")
        try:
            return await asyncio.to_thread(hca.counters)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=503, detail=f"HCA port unreadable: {exc}") from exc

    def require_residency() -> ResidencyIndex:
        if residency is None:
            raise HTTPException(status_code=404, detail="engine publishes no cache events")
        return residency

    @app.get(RESIDENCY_PATH)
    async def residency_snapshot() -> dict[str, Any]:
        identity = await current_identity()
        index = require_residency()
        return {
            **index.snapshot(),
            "epoch": epoch,
            "process_start_time_seconds": identity.process_start_time_seconds,
        }

    @app.get(RESIDENCY_PATH + "/events")
    async def residency_events(after: int) -> dict[str, Any]:
        await current_identity()
        index = require_residency()
        result = index.changes_after(after)
        if result is None:
            raise HTTPException(status_code=410, detail="resynchronise from the residency snapshot")
        return {
            "epoch": epoch,
            "sequence": result.sequence,
            "block_size": result.block_size,
            "reason": result.reason,
            "changes": result.changes,
        }

    return app


def _kubelet(pod: str | None) -> Callable[[], dict[str, int]] | None:
    """Return the kubelet restart count of each container of `pod`, read from the pod status."""
    if pod is None:
        return None
    namespace, name = pod.split("/")
    return restarts.Cached(lambda: restarts.pod_restarts(read_pod(namespace, name)))


# How often a pod sidecar checks that the engine process it serves still runs.
POD_WATCH_S = 1.0


def watch_process(process: Callable[[], float]) -> None:
    """Stop this sidecar once the engine process that `process` clocks has ended.

    In a pod, the kubelet then restarts the sidecar, which serves the replacement engine
    container's own attestation.
    """

    def watch() -> None:
        while True:
            time.sleep(POD_WATCH_S)
            try:
                process()
            except ValueError as error:
                print(f"narwhal-attest: {error}; stopping", file=sys.stderr, flush=True)
                os.kill(os.getpid(), signal.SIGTERM)
                return

    threading.Thread(target=watch, name="engine-process-watch", daemon=True).start()


def main(
    argv: list[str] | None = None,
    *,
    engine_headers: Mapping[str, str] | None = None,
    evidence: Callable[[], dict[str, Any]] | None = None,
) -> int:
    """Run the sidecar.

    `engine_headers` is the engine's authorization header, for the identity reads that need it.
    The contract tool passes the headers of its launch. Without it, the header holds
    the key in the variable that `--engine-key-env` names. `evidence` is the evidence of a pod
    sidecar, which `build_app` serves.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    add_version_argument(parser)
    parser.add_argument("--document", required=True, help="attestation document JSON")
    parser.add_argument("--engine-base", required=True, help="engine HTTP base URL")
    parser.add_argument(
        "--backend",
        default=DEFAULT_BACKEND,
        choices=backend_names(),
        help="engine backend (default: %(default)s)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: %(default)s)")
    parser.add_argument("--port", type=int, default=8010, help="TCP port (default: %(default)s)")
    parser.add_argument(
        "--timeout-s",
        type=float,
        default=5.0,
        help="engine identity HTTP timeout in seconds (default: %(default)s)",
    )
    parser.add_argument(
        "--engine-key-env",
        metavar="NAME",
        help="environment variable holding the engine API key, sent as a bearer token on the "
        "identity reads that need it",
    )
    parser.add_argument(
        "--kv-events",
        type=Path,
        help="directory holding the engine's cache-event sockets. It enables residency routes",
    )
    parser.add_argument("--model", help="served model name; required with --kv-events")
    parser.add_argument(
        "--hca",
        metavar="DEVICE:PORT",
        help="HCA port the engine sends KV through, even to engines on its own host. It "
        "enables the HCA counter route",
    )
    parser.add_argument(
        "--hca-host",
        help="the engine's host by name, such as its Kubernetes node. The HCA counter route "
        "reports it, so that engines whose hosts share a kernel are told apart",
    )
    process_owner = parser.add_mutually_exclusive_group()
    process_owner.add_argument(
        "--engine-container", help="engine container whose start time identifies the process"
    )
    process_owner.add_argument(
        "--engine-pid", type=int, help="engine process ID whose start time identifies the process"
    )
    process_owner.add_argument(
        "--engine-pod-container",
        help="engine container of this pod, by runtime container ID. Its first process in the "
        "shared process namespace identifies the engine. The sidecar exits once it ends",
    )
    parser.add_argument(
        "--pod",
        metavar="NAMESPACE/NAME",
        help="this engine pod, whose containers' kubelet restart counts /metrics exports",
    )
    args = parser.parse_args(argv)
    if args.pod is not None and args.pod.count("/") != 1:
        parser.error("--pod must be NAMESPACE/NAME")
    if not 0 <= args.port <= 65535:
        parser.error(f"--port must be between 0 and 65535, got {args.port}")
    if args.kv_events is not None and not args.model:
        parser.error("--kv-events requires --model")
    headers = dict(engine_headers or {})
    if engine_headers is None and args.engine_key_env is not None:
        key = os.environ.get(args.engine_key_env)
        if not key:
            parser.error(f"--engine-key-env {args.engine_key_env} is not set in the environment")
        headers = {"authorization": f"Bearer {key}"}
    hca = None
    if args.hca is not None:
        try:
            hca = HcaPort.parse(args.hca)
        except ValueError as exc:
            parser.error(f"--hca: {exc}")
    if args.hca_host is not None:
        if hca is None or not args.hca_host.strip():
            parser.error("--hca-host names the host of --hca's port")
        hca = dataclasses.replace(hca, host=args.hca_host)
    from ..cli_errors import failure

    backend = load_backend(args.backend)
    process = None
    if args.engine_container is not None or args.engine_pid is not None:
        process = process_clock(container=args.engine_container, pid=args.engine_pid)
    elif args.engine_pod_container is None and not backend.identity.reports_process_start:
        parser.error(
            f"--backend {args.backend} requires --engine-container, --engine-pid or "
            "--engine-pod-container"
        )

    try:
        document = AttestationDocument.load(args.document)
    except (OSError, ValueError) as exc:
        return failure("narwhal-attest", f"load document {args.document}", exc, 2)
    try:
        if args.engine_pod_container is not None:
            process = pod_clock(args.engine_pod_container)
        identity = asyncio.run(
            fetch_engine_identity(
                args.engine_base,
                timeout_s=args.timeout_s,
                headers=headers,
                reader=backend.identity,
                process=process,
            )
        )
        if identity.version != document.contract.engine_version:
            raise ValueError(
                f"engine runs version {identity.version}, "
                f"document expects {document.contract.engine_version}"
            )
    except (OSError, ValueError, httpx.HTTPError, subprocess.SubprocessError) as exc:
        return failure("narwhal-attest", f"attest engine {args.engine_base}", exc, 1)
    residency = feed = None
    if args.kv_events is not None:
        residency = ResidencyIndex(
            args.model,
            document.contract.fingerprint(),
            min_block_tokens=backend.kv_events.min_block_tokens,
        )
        feed = ResidencyFeed(
            residency,
            f"ipc://{args.kv_events / EVENTS_SOCKET}",
            f"ipc://{args.kv_events / REPLAY_SOCKET}",
            decoder=backend.kv_events,
        )
        feed.start()
    if args.engine_pod_container is not None and process is not None:
        watch_process(process)
    try:
        uvicorn.run(
            build_app(
                document,
                args.engine_base,
                identity,
                timeout_s=args.timeout_s,
                residency=residency,
                reader=backend.identity,
                process=process,
                hca=hca,
                supervised=restarts.supervisor("sidecar"),
                kubelet=_kubelet(args.pod),
                headers=headers,
                evidence=evidence,
                metrics_path=backend.metrics.path,
            ),
            host=args.host,
            port=args.port,
        )
    finally:
        if feed is not None:
            feed.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
