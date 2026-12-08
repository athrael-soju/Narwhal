"""Role changes of SGLang engines through their role switch route."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import Any

import httpx

from ...engines.role_switch import ROLE_SWITCH_TIMEOUT_S, EngineHeldRoles
from ...types import Role
from .identity import server_info
from .plan import ROLE_SWITCH_CONNECTORS
from .runtime import PENDING_RELEASES

SWITCH_PATH = "/pd_role_switch"
IDLE_WAIT_S = 10.0
# SGLang releases the KV memory of an aborted transfer within 30 s.
RELEASE_WAIT_S = 45.0
IDLE_POLL_S = 0.2


def _scheduler(info: Any) -> dict[str, Any]:
    states = info.get("internal_states") if isinstance(info, dict) else None
    state = states[0] if isinstance(states, list) and states else {}
    return state if isinstance(state, dict) else {}


def current_role(info: Any) -> str | None:
    """Role in the server information of an engine."""
    mode = _scheduler(info).get("disaggregation_mode")
    return mode if mode in (Role.PREFILL.value, Role.DECODE.value) else None


def graph_memory(info: Any, launch: Mapping[str, Any] | None) -> float | None:
    """CUDA graph memory for decode, from the engine or its launch record."""
    value = _scheduler(info).get("decode_cuda_graph_memory_gb")
    if not (isinstance(value, int | float) and value > 0) and launch is not None:
        value = launch.get("decode_cuda_graph_memory_gb")
    return float(value) if isinstance(value, int | float) and value > 0 else None


class SglangRoleSwitch(EngineHeldRoles):
    """Role switcher that asks an idle SGLang engine to change role."""

    requires_idle = True
    connectors = frozenset(ROLE_SWITCH_CONNECTORS)
    write_paths = (SWITCH_PATH,)

    async def role(self, client: httpx.AsyncClient, base: str) -> Role | None:
        """Role reported by an engine."""
        mode = current_role(await server_info(client, base))
        return None if mode is None else Role(mode)

    async def change_role(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None,
        *,
        wait_releases: bool = False,
    ) -> bool:
        """Ask an engine to change role once it is idle, and return whether the role changed."""
        state = await server_info(client, base)
        if current_role(state) == role.value:
            return False
        body: dict[str, Any] = {"new_role": role.value}
        if role is Role.DECODE and (memory := graph_memory(state, launch)) is not None:
            body["decode_cuda_graph_memory_gb"] = memory
        limits = client.timeout
        timeout = httpx.Timeout(
            connect=limits.connect,
            read=None if limits.read is None else max(limits.read, ROLE_SWITCH_TIMEOUT_S),
            write=limits.write,
            pool=limits.pool,
        )
        started = busy_since = time.monotonic()
        while True:
            response = await client.post(f"{base}{SWITCH_PATH}", json=body, timeout=timeout)
            now = time.monotonic()
            if wait_releases and PENDING_RELEASES in response.text:
                busy_since = now
            waited = now - started >= RELEASE_WAIT_S or now - busy_since >= IDLE_WAIT_S
            if "not idle" not in response.text or waited:
                break
            await asyncio.sleep(IDLE_POLL_S)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or result.get("success") is not True:
            message = result.get("message") if isinstance(result, dict) else result
            raise ValueError(f"engine refused the switch to {role.value}: {message}")
        return True
