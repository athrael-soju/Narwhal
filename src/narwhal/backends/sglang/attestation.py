"""Attestation captures and contract evidence of an SGLang engine."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx

from ...deployment.attestation_contract import evidence
from ...deployment.attestation_contract.capture import Capture, CaptureContext
from ...deployment.attestation_contract.document import AttestationContext, AttestationEvidence
from ...deployment.attestation_contract.evidence import (
    engine_environment,
)
from ...deployment.launch_engine.plan import option
from .identity import SERVER_INFO_PATH, server_version

SECRET_FIELDS = ("api_key", "admin_api_key")
SERVER_FIELDS = (
    "version",
    "dtype",
    "kv_cache_dtype",
    "attention_backend",
    "decode_attention_backend",
    "prefill_attention_backend",
    "page_size",
    "disaggregation_transfer_backend",
    "speculative_algorithm",
    "max_running_requests",
)
LAUNCH_VARYING_FLAGS = frozenset(
    (
        "--host",
        "--port",
        "--served-model-name",
        "--kv-events-config",
        "--model-path",
        "--nccl-port",
    )
)


def server_fields(client: httpx.Client, base: str, checked: dict) -> dict[str, Any]:
    """Version and server settings reported by the live engine."""
    info = client.get(f"{base}{SERVER_INFO_PATH}")
    info.raise_for_status()
    payload = info.json()
    if not isinstance(payload, dict):
        raise ValueError("/server_info returned no object")
    if server_version(payload) != checked["engine_version"]:
        raise ValueError("HTTP version differs from the checked runtime")
    server = {name: payload.get(name) for name in SERVER_FIELDS}
    if any(name in json.dumps(server) for name in SECRET_FIELDS):
        raise ValueError("Server evidence must not hold credentials")
    return server


def capture_server(run: Path, out: Path) -> Path:
    """Record the version and server settings of the live engine."""
    return evidence.capture_server(run, out, server_fields)


def attestation_captures(context: CaptureContext) -> list[Capture]:
    """Captures that an attestation of an SGLang engine needs."""
    run, attempt = context.run, context.attempt
    return [Capture("server-info", "server-info.json", lambda: capture_server(run, attempt))]


_STARTUP_CAP = re.compile(r"\bmax_running_requests=(\d+)")


def request_cap(args: list[str], startup_log: str, *, chosen: bool) -> int | None:
    """Running request limit that the engine serves, checked against its launch arguments."""
    requested = option(args, "--max-running-requests")
    served = {int(value) for value in _STARTUP_CAP.findall(startup_log)}
    if requested is None:
        return min(served, default=None)
    if not served:
        if chosen:
            return int(requested)
        raise ValueError(
            "SGLang didn't log a max_running_requests line at startup, so capture can't record "
            "the engine's running request limit. Set NARWHAL_MAX_SEQUENCES to choose the limit."
        )
    if chosen and served != {int(requested)}:
        raise ValueError(
            f"The engine serves at most {min(served)} running requests, below its "
            f"--max-running-requests {requested}. Lower NARWHAL_MAX_SEQUENCES to "
            f"{min(served)}, or give SGLang more GPU memory for its KV cache."
        )
    return min(*served, int(requested))


def attestation_evidence(context: AttestationContext) -> AttestationEvidence:
    """Contract fields of an SGLang engine with the capture that backs each."""
    run, plan = context.run, context.plan
    transfer = plan["connector"]
    served = request_cap(
        plan["args"],
        context.startup_log.read_text(),
        chosen=transfer.get("max_running_requests_set", True),
    )
    server_path, server = evidence.recorded_server(context)
    if server.get("disaggregation_transfer_backend") != transfer["transfer_backend"]:
        raise ValueError("Live transfer backend differs from the launch plan")
    if str(server.get("page_size")) != option(plan["args"], "--page-size"):
        raise ValueError("Live page size differs from the launch plan")
    if server.get("decode_attention_backend") != option(plan["args"], "--decode-attention-backend"):
        raise ValueError("Live decode attention backend differs from the launch plan")
    if server.get("prefill_attention_backend") != option(
        plan["args"], "--prefill-attention-backend"
    ):
        raise ValueError("Live prefill attention backend differs from the launch plan")
    env = engine_environment(run, plan, context.identity)
    contract = {
        "connector_version": 0,
        "model_dtype": server["dtype"],
        "attention_backend": server["attention_backend"],
        "kv_cache_dtype": server["kv_cache_dtype"],
        "cross_layers_blocks": None,
        "hybrid_kv_cache_manager": None,
        "connector": transfer["transfer_backend"],
        "kv_role": "",
        "transfer_mode": "",
        "speculative_config": server.get("speculative_algorithm") or "disabled",
        "enforce_handshake_compat": None,
    }
    sources = {
        "engine_version": server_path,
        "model_dtype": server_path,
        "attention_backend": server_path,
        "kv_cache_dtype": server_path,
        "connector": run / "launch.json",
        "speculative_config": server_path,
    }
    launch = {
        "bootstrap": {
            "bootstrap_host": env["NARWHAL_SGLANG_BOOTSTRAP_HOST"],
            "bootstrap_port": int(env["NARWHAL_SGLANG_BOOTSTRAP_PORT"]),
        },
        "role_switch": transfer["role_switch"],
        **(
            {"decode_cuda_graph_memory_gb": transfer["decode_cuda_graph_memory_gb"]}
            if "decode_cuda_graph_memory_gb" in transfer
            else {}
        ),
        **({"max_running_requests": served} if served is not None else {}),
    }
    return AttestationEvidence(server.get("version"), contract, sources, launch)
