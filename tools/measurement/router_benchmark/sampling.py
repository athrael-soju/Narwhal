"""Samples of router, client and engine CPU time and metrics during a rate."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx

from narwhal.deployment.ssh.reconcile import metric_values
from narwhal.observability.metrics import families
from tools.measurement.simulated_engine import LATE_TICKS_METRIC

from .cpus import Allocation, cpu_times, proc_seconds
from .processes import ROUTER_HEADERS, Children


def late_ticks(text: str) -> int:
    """Late tick count from a simulated engine's metrics text."""
    found = families.values(families.samples(text), LATE_TICKS_METRIC)
    if not found:
        raise ValueError(f"simulated engine /metrics lacks {LATE_TICKS_METRIC}")
    return int(found[0])


async def edge_sample(http: httpx.AsyncClient, base: str, children: Children) -> dict:
    """Router CPU time and router state before or after a rate."""
    mono = time.monotonic()
    if children.router is None:
        raise RuntimeError("the router is not running")
    router_cpu = proc_seconds(children.router.pid)
    response = await http.get(base + "/narwhal/state", headers=ROUTER_HEADERS)
    response.raise_for_status()
    return {"mono": mono, "router_cpu_s": router_cpu, "state": response.json()}


async def steady_sample(
    http: httpx.AsyncClient,
    base: str,
    children: Children,
    allocation: Allocation,
    engines: list[dict],
) -> dict:
    """CPU times, router metrics and engine late ticks at one edge of the steady window."""
    mono = time.monotonic()
    if children.router is None:
        raise RuntimeError("the router is not running")
    router_cpu = proc_seconds(children.router.pid)
    clients = {key: proc_seconds(proc.pid) for key, proc in children.clients.items()}
    engine_cpu = {iid: proc_seconds(proc.pid) for iid, proc in children.engines.items()}
    stat = Path("/proc/stat").read_text()
    cores = {
        str(cpu): cpu_times(stat, cpu) for cpu in (allocation.router, *allocation.router_siblings)
    }
    responses = await asyncio.gather(
        http.get(base + "/metrics", headers=ROUTER_HEADERS),
        *(http.get(line["url"] + "/metrics") for line in engines),
    )
    for response in responses:
        response.raise_for_status()
    return {
        "mono": mono,
        "router_cpu_s": router_cpu,
        "clients": clients,
        "engines": engine_cpu,
        "cores": cores,
        "router_metrics": metric_values(responses[0].text),
        "late_ticks": {
            line["iid"]: late_ticks(response.text)
            for line, response in zip(engines, responses[1:], strict=True)
        },
    }
