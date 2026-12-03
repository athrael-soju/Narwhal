from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Mapping
from typing import Any, ClassVar

import httpx

from ..types import Role, RoleModel

ROLE_SWITCH_TIMEOUT_S = 60.0


class RoleSwitcher(ABC):
    model: ClassVar[RoleModel]
    requires_idle: ClassVar[bool] = False
    connectors: ClassVar[frozenset[str] | None] = None

    @property
    def engine_held(self) -> bool:
        return self.model is RoleModel.ENGINE

    @abstractmethod
    async def switch(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
    ) -> None: ...

    async def place(
        self,
        client: httpx.AsyncClient,
        producer: tuple[str, Mapping[str, Any] | None],
        consumer: tuple[str, Mapping[str, Any] | None],
    ) -> None:
        await self.switch(client, producer[0], Role.PREFILL, producer[1])
        await self.switch(client, consumer[0], Role.DECODE, consumer[1])

    def stale_handoff(self, producer: str, consumer: str) -> bool:
        return False

    def record_handoff(self, producer: str, consumer: str) -> None:
        return None

    def forget(self, base: str) -> None:
        return None

    async def refresh(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
    ) -> None:
        return None

    async def role(self, client: httpx.AsyncClient, base: str) -> Role | None:
        return None


class FixedRoles(RoleSwitcher):
    model = RoleModel.FIXED

    async def switch(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
    ) -> None: ...


class RouterRoleSwitch(RoleSwitcher):
    model = RoleModel.ROUTER

    async def switch(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
    ) -> None: ...


class EngineHeldRoles(RoleSwitcher):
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
    ) -> bool: ...

    async def switch(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
    ) -> None:
        base = base.rstrip("/")
        if not await self.change_role(client, base, role, launch):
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
        await super().place(client, producer, consumer)
        if self.stale_handoff(producer[0], consumer[0]):
            await self.refresh(client, consumer[0], Role.DECODE, consumer[1])
        self.record_handoff(producer[0], consumer[0])

    def stale_handoff(self, producer: str, consumer: str) -> bool:
        source, target = producer.rstrip("/"), consumer.rstrip("/")
        received = self._received.get(target)
        generation = self._generations.get(source, 0)
        return received is None or received.get(source, generation) != generation

    def forget(self, base: str) -> None:
        base = base.rstrip("/")
        self._received.pop(base, None)
        self._generations[base] = self._generations.get(base, 0) + 1

    def record_handoff(self, producer: str, consumer: str) -> None:
        if not self.stale_handoff(producer, consumer):
            source, target = producer.rstrip("/"), consumer.rstrip("/")
            self._received[target][source] = self._generations.get(source, 0)

    async def refresh(
        self,
        client: httpx.AsyncClient,
        base: str,
        role: Role,
        launch: Mapping[str, Any] | None = None,
    ) -> None:
        other = Role.DECODE if role is Role.PREFILL else Role.PREFILL
        await self.switch(client, base, other, launch)
        await self.switch(client, base, role, launch)


async def current_roles(
    switcher: RoleSwitcher,
    client: httpx.AsyncClient,
    launches: Mapping[str, Mapping[str, Any] | None],
) -> dict[str, tuple[Role, Mapping[str, Any] | None]]:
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
