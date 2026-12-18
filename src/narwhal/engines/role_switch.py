"""Role changes of engines between prefill and decode."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Mapping
from typing import Any, ClassVar

import httpx

from ..types import Role, RoleModel

ROLE_SWITCH_TIMEOUT_S = 60.0


class RoleSwitcher(ABC):
    """Way that a backend changes an engine between prefill and decode."""

    model: ClassVar[RoleModel]
    requires_idle: ClassVar[bool] = False
    connectors: ClassVar[frozenset[str] | None] = None
    # Engine routes whose POSTs change the role; a router with a lease sends them through the
    # engine's sidecar, which refuses a stale lease epoch.
    write_paths: ClassVar[tuple[str, ...]] = ()

    @property
    def engine_held(self) -> bool:
        """Whether each engine holds its own role."""
        return self.model is RoleModel.ENGINE

    @abstractmethod
    async def switch(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
        *,
        wait_releases: bool = False,
    ) -> None:
        """Change the role of an engine, optionally after it releases KV memory."""
        ...

    async def place(
        self,
        client: httpx.AsyncClient,
        producer: tuple[str, Mapping[str, Any] | None],
        consumer: tuple[str, Mapping[str, Any] | None],
    ) -> None:
        """Set a producer to prefill and a consumer to decode."""
        await self.switch(client, producer[0], Role.PREFILL, producer[1])
        await self.switch(client, consumer[0], Role.DECODE, consumer[1])

    def stale_handoff(self, producer: str, consumer: str) -> bool:
        """Whether a consumer must refresh its role before it receives from a producer."""
        return False

    def record_handoff(self, producer: str, consumer: str) -> None:
        """Record that a consumer received from a producer."""
        return None

    def forget(self, base: str) -> None:
        """Drop the handoff state of an engine."""
        return None

    async def refresh(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
        *,
        wait_releases: bool = False,
    ) -> None:
        """Apply an engine's role again so that it reconnects to its producers."""
        return None

    async def role(self, client: httpx.AsyncClient, base: str) -> Role | None:
        """Role reported by an engine, when the backend can read it."""
        return None


class FixedRoles(RoleSwitcher):
    """Roles fixed when the engines launch."""

    model = RoleModel.FIXED

    async def switch(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
        *,
        wait_releases: bool = False,
    ) -> None:
        """Leave the engine in its launch role."""
        ...


class RouterRoleSwitch(RoleSwitcher):
    """Roles assigned by the router with no change on the engine."""

    model = RoleModel.ROUTER

    async def switch(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
        *,
        wait_releases: bool = False,
    ) -> None:
        """Accept the role with no call to the engine."""
        ...


class EngineHeldRoles(RoleSwitcher):
    """Roles held by the engines, with the producer generations seen by each consumer."""

    model = RoleModel.ENGINE

    def __init__(self) -> None:
        self._generations: dict[str, int] = {}
        self._received: dict[str, dict[str, int]] = {}

    @abstractmethod
    async def change_role(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None,
        *,
        wait_releases: bool = False,
    ) -> bool:
        """Ask an engine to change role and return whether the role changed."""
        ...

    async def switch(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
        *,
        wait_releases: bool = False,
    ) -> None:
        """Change an engine to a role and start a new generation when it becomes a producer."""
        base = base.rstrip("/")
        if not await self.change_role(client, base, role, launch, wait_releases=wait_releases):
            return
        self._received[base] = {}
        if role is Role.PREFILL:
            self._generations[base] = self._generations.get(base, 0) + 1

    async def place(
        self,
        client: httpx.AsyncClient,
        producer: tuple[str, Mapping[str, Any] | None],
        consumer: tuple[str, Mapping[str, Any] | None],
    ) -> None:
        """Set a producer and a consumer to their roles and refresh a stale consumer."""
        await super().place(client, producer, consumer)
        if self.stale_handoff(producer[0], consumer[0]):
            await self.refresh(client, consumer[0], Role.DECODE, consumer[1])
        self.record_handoff(producer[0], consumer[0])

    def stale_handoff(self, producer: str, consumer: str) -> bool:
        """Whether a consumer last received from an earlier generation of a producer."""
        source, target = producer.rstrip("/"), consumer.rstrip("/")
        received = self._received.get(target)
        generation = self._generations.get(source, 0)
        return received is None or received.get(source, generation) != generation

    def forget(self, base: str) -> None:
        """Drop the handoff state of an engine and start a new generation for it."""
        base = base.rstrip("/")
        self._received.pop(base, None)
        self._generations[base] = self._generations.get(base, 0) + 1

    def record_handoff(self, producer: str, consumer: str) -> None:
        """Record that a consumer received from the current generation of a producer."""
        if not self.stale_handoff(producer, consumer):
            source, target = producer.rstrip("/"), consumer.rstrip("/")
            self._received[target][source] = self._generations.get(source, 0)

    async def refresh(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
        *,
        wait_releases: bool = False,
    ) -> None:
        """Switch an engine to the other role and back, optionally after it releases KV memory."""
        other = Role.DECODE if role is Role.PREFILL else Role.PREFILL
        await self.switch(client, base, other, launch, wait_releases=wait_releases)
        # Forget the old paths first so that an interrupted refresh runs again.
        self._received.pop(base.rstrip("/"), None)
        await self.switch(client, base, role, launch, wait_releases=wait_releases)


async def current_roles(
    switcher: RoleSwitcher,
    client: httpx.AsyncClient,
    launches: Mapping[str, Mapping[str, Any] | None],
) -> dict[str, tuple[Role, Mapping[str, Any] | None]]:
    """Role reported by each engine, with its launch record."""
    roles: dict[str, tuple[Role, Mapping[str, Any] | None]] = {}
    for base, launch in launches.items():
        try:
            role = await switcher.role(client, base)
        except (httpx.HTTPError, ValueError):
            continue
        if role is not None:
            roles[base] = (role, launch)
    return roles


async def restore_roles(
    switcher: RoleSwitcher,
    client: httpx.AsyncClient,
    roles: Mapping[str, tuple[Role, Mapping[str, Any] | None]],
) -> None:
    """Return the engines to recorded roles, producers first, and refresh the stale consumers."""
    failures: list[str] = []

    async def attempt(base: str, change: Awaitable[None]) -> bool:
        try:
            await change
        except (httpx.HTTPError, ValueError) as exc:
            failures.append(f"{base}: {type(exc).__name__}: {exc}")
            return False
        return True

    ordered = sorted(roles.items(), key=lambda item: item[1][0] is not Role.PREFILL)
    restored = [
        (base, role, launch)
        for base, (role, launch) in ordered
        if await attempt(base, switcher.switch(client, base, role, launch))
    ]
    producers = [base for base, role, _ in restored if role is Role.PREFILL]
    for base, role, launch in restored:
        if role is Role.DECODE and any(switcher.stale_handoff(p, base) for p in producers):
            await attempt(base, switcher.refresh(client, base, role, launch))
    if failures:
        raise ValueError("; ".join(failures))
