"""Backend contract for starting an engine binary directly and measuring its nominal figures."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx

PROBE_TIMEOUT_S = 120.0


@dataclass(frozen=True)
class DirectEngine:
    """Settings of one engine started directly from a binary."""

    model: Path
    served_name: str
    host: str
    port: int
    runtime: dict[str, Any]
    shared_dir: Path
    accelerated: bool
    threads: int


@dataclass(frozen=True)
class NominalFigures:
    """Prefill and decode timings and capacity measured on one engine."""

    prefill_token_s: float
    token_interval_s: float
    kv_capacity_tokens: int
    max_requests: int


class DirectStart(ABC):
    """Backend hooks for starting an engine binary directly and measuring it."""

    key_variable: str | None = None

    @abstractmethod
    def check(self, binary: Path, runtime: dict[str, Any]) -> str:
        """Version reported by the engine binary."""
        ...

    @abstractmethod
    def command(self, binary: Path, engine: DirectEngine) -> list[str]:
        """Command line that starts the engine."""
        ...

    def environment(
        self, binary: Path, inherited: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        """Environment variables needed by the engine binary."""
        return {}

    @abstractmethod
    def probe(self, served_name: str) -> tuple[str, dict[str, Any]]:
        """Endpoint path and request body of the measurement request."""
        ...

    def probe_requests(self, runtime: dict[str, Any]) -> int:
        """Number of concurrent measurement requests sent to each engine."""
        return 1

    @abstractmethod
    def figures(self, reply: dict[str, Any], runtime: dict[str, Any]) -> NominalFigures:
        """Nominal figures read from the reply to a measurement request."""
        ...


def measure(
    start: DirectStart,
    fleet: dict,
    runtime: dict,
    headers: Mapping[str, str] | None = None,
) -> dict[str, NominalFigures]:
    """Nominal figures of every engine in a fleet, measured with concurrent requests."""
    endpoint, body = start.probe(fleet["model"])
    each = start.probe_requests(runtime)
    if each < 1:
        raise ValueError("an engine is measured with at least one request")
    engines = [engine for engine in fleet["engines"] for _ in range(each)]

    def one(engine: dict) -> NominalFigures:
        reply = client.post(engine["url"] + endpoint, json=body)
        reply.raise_for_status()
        return start.figures(reply.json(), runtime)

    client = httpx.Client(
        timeout=PROBE_TIMEOUT_S,
        trust_env=False,
        headers=dict(headers or {}),
        limits=httpx.Limits(max_connections=len(engines)),
    )
    pool = ThreadPoolExecutor(max_workers=len(engines))
    try:
        pending = [pool.submit(one, engine) for engine in engines]
        wait(pending, return_when=FIRST_EXCEPTION)
        measured = [future.result() for future in pending if future.done()]
        if len(measured) != len(pending):
            raise ValueError("an engine measurement ended early")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        client.close()
    figures = {}
    for index, engine in enumerate(fleet["engines"]):
        own = measured[index * each : (index + 1) * each]
        figures[engine["iid"]] = replace(
            own[0],
            prefill_token_s=sum(f.prefill_token_s for f in own) / each,
            token_interval_s=sum(f.token_interval_s for f in own) / each,
        )
    return figures
