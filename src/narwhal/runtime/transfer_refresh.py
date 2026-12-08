"""Refresh of the transfer state of decode engines with a stale handoff path."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from ..types import Role

if TYPE_CHECKING:
    from ..serving.router.routing import NarwhalRouter

log = logging.getLogger("narwhal.transfer_refresh")


class TransferRefresh:
    """Running transfer refreshes, the engine held for one and the producers waiting for one."""

    def __init__(self) -> None:
        self.tasks: set[asyncio.Task[None]] = set()
        self.held: str | None = None
        self.waiting: set[str] = set()


def stale_consumers(router: NarwhalRouter) -> dict[str, list[str]]:
    """Decode engines with a stale handoff path, each with the prefill engines on that path."""
    held = router.transfer_refresh.held
    live = router.scheduler.live_instances()
    if held is not None and held in router.monitor.instances:
        live.append(router.monitor.instances[held])
    waiting = [
        inst
        for iid, inst in router.monitor.instances.items()
        if iid in router.transfer_refresh.waiting and inst not in live
    ]
    producers = [inst.iid for inst in (*live, *waiting) if inst.role is Role.PREFILL]
    stale: dict[str, list[str]] = {}
    for inst in live:
        if inst.role is not Role.DECODE:
            continue
        if owed := [p for p in producers if router.stale_handoff(p, inst.iid)]:
            stale[inst.iid] = owed
    return stale


async def _refresh(router: NarwhalRouter, iid: str, producers: list[str]) -> None:
    state = router.transfer_refresh
    try:
        error = await router.refresh_transfer_state(iid)
    finally:
        if state.held == iid:
            state.held = None
    if error is None:
        log.info("refreshed %s's transfer state for %s", iid, ", ".join(producers))
    else:
        log.warning("transfer state refresh of %s failed: %s", iid, error)


def refresh_consumers(router: NarwhalRouter) -> None:
    """Refresh one idle stale decode engine, or hold a busy one out of placement for its refresh."""
    state = router.transfer_refresh
    if not router.role_switch.engine_held or state.tasks:
        return
    stale = stale_consumers(router)
    instances = router.monitor.instances
    if state.held is not None and state.held not in stale:
        router.scheduler.availability.switching.discard(state.held)
        state.held = None
    idle = [iid for iid in stale if not instances[iid].prefill and not instances[iid].decode]
    if idle:
        iid = state.held if state.held in idle else idle[0]
        task = asyncio.create_task(_refresh(router, iid, stale[iid]))
        state.tasks.add(task)
        task.add_done_callback(state.tasks.discard)
        return
    if state.held is not None:
        return
    decodes = router.scheduler.role_pool(Role.DECODE, router.scheduler.live_instances())
    owed = {p for producers in stale.values() for p in producers}
    serving = {inst.iid for inst in router.scheduler.live_instances(Role.PREFILL)}
    if serving and len(decodes) < 2:
        owed &= serving
    starved = any(not router.scheduler.has_fresh_consumer(p, decodes) for p in owed)
    if starved:
        held = min(stale, key=lambda iid: (len(instances[iid].decode), iid))
        router.scheduler.availability.switching.add(held)
        state.held = held
        log.info("holding %s out of placement to refresh its transfer state", held)


async def refresh_idle_consumers(router: NarwhalRouter) -> None:
    """Refresh every idle decode engine with a stale handoff path."""
    if not router.role_switch.engine_held:
        return
    instances = router.monitor.instances
    for iid, producers in stale_consumers(router).items():
        if not instances[iid].prefill and not instances[iid].decode:
            await _refresh(router, iid, producers)
