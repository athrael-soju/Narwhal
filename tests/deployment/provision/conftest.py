"""Fixtures and fakes for the provision tests."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from narwhal.deployment.spec.hosts import Host

RUNTIME = {
    "backend": "vllm",
    "expected_packages": {"vllm": "0.11.0", "nixl": "0.6.0"},
    "model_dtype": "bfloat16",
    "kv_cache_dtype": "auto",
    "block_size": 128,
    "context_length": 4096,
    "max_sequences": 8,
    "environment": {},
    "extra_args": ["--gpu-memory-utilization", "0.9", "--enforce-eager"],
}


def launch_entry(gpu_ids: list[str] | None = None, **changes: Any) -> dict[str, Any]:
    """CUDA ucx_tcp launch record entry."""
    entry = {
        "accelerator": "gpu-a",
        "gpu_ids": gpu_ids or ["0"],
        "tensor_parallel_size": len(gpu_ids or ["0"]),
        "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
        "accelerator_devices": ["/dev/nvidia0"],
        "network_mode": "host",
        "transfer": {"transport": "ucx_tcp", "net_devices": "eth1", "devices": []},
        "sources": {"allocation": "a", "devices": "d", "transfer": "t"},
        "runtime": copy.deepcopy(RUNTIME),
    }
    return entry | changes


def launch_document(**engines: dict[str, Any]) -> dict[str, Any]:
    """Engine launch document for `engines`."""
    return {"schema": "narwhal.engine-launch", "schema_version": 1, "engines": engines}


class FakeShell:
    """Recording fake shell for host operations and payloads."""

    def __init__(self, replies: dict[str, str] | None = None) -> None:
        self.replies = replies or {}
        self.calls: list[tuple[str, str, bytes | None]] = []

    def run(
        self,
        host: Host,
        stage: str,
        operation: str,
        script: str,
        *,
        payload: Path | None = None,
        reason: str | None = None,
    ) -> str:
        self.calls.append((host.id, operation, payload.read_bytes() if payload else None))
        return self.replies.get(operation, "")


@pytest.fixture
def shell() -> FakeShell:
    """Fake shell with empty replies."""
    return FakeShell()
