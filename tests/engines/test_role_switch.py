"""Tests for engine-held roles, stale handoffs and the restore of recorded roles."""

from __future__ import annotations

import httpx
import pytest

from narwhal.engines.role_switch import (
    EngineHeldRoles,
    FixedRoles,
    current_roles,
    restore_roles,
)
from narwhal.types import Role

pytestmark = pytest.mark.anyio

P, D = "http://p:8000", "http://d:8000"


class HeldRoles(EngineHeldRoles):
    """Role switcher that keeps roles in memory and fails for broken engines."""

    def __init__(self, roles: dict[str, Role] | None = None, broken: tuple[str, ...] = ()):
        super().__init__()
        self.roles = dict(roles or {})
        self.broken = broken
        self.switches: list[tuple[str, Role]] = []

    async def change_role(self, client, base, role, launch, *, wait_releases=False) -> bool:
        """Set the role of an engine and record the switch."""
        if base in self.broken:
            raise httpx.ConnectError(f"{base} down")
        if self.roles.get(base) is role:
            return False
        self.roles[base] = role
        self.switches.append((base, role))
        return True

    async def role(self, client, base):
        """Role held for an engine."""
        if base in self.broken:
            raise httpx.ConnectError(f"{base} down")
        return self.roles.get(base)


async def test_place_refreshes_a_consumer_that_has_not_seen_the_producer():
    switcher = HeldRoles({P: Role.PREFILL, D: Role.DECODE})

    await switcher.place(None, (P, None), (D, None))

    assert switcher.switches == [(D, Role.PREFILL), (D, Role.DECODE)]
    assert switcher.stale_handoff(P, D) is False


async def test_a_new_producer_generation_makes_its_consumers_stale():
    switcher = HeldRoles({P: Role.PREFILL, D: Role.DECODE})
    await switcher.place(None, (P, None), (D, None))

    await switcher.switch(None, P, Role.DECODE)
    await switcher.switch(None, P + "/", Role.PREFILL)

    assert switcher.stale_handoff(P, D) is True


async def test_an_interrupted_refresh_stays_due(monkeypatch):
    switcher = HeldRoles({P: Role.PREFILL, D: Role.DECODE})
    await switcher.place(None, (P, None), (D, None))
    change = switcher.change_role

    async def fail_decode(client, base, role, launch, **options):
        if role is Role.DECODE:
            raise httpx.ReadTimeout("no answer")
        return await change(client, base, role, launch, **options)

    monkeypatch.setattr(switcher, "change_role", fail_decode)
    with pytest.raises(httpx.ReadTimeout):
        await switcher.refresh(None, D, Role.DECODE)

    assert switcher.stale_handoff(P, D) is True


async def test_a_forgotten_engine_reads_as_stale_to_every_peer():
    switcher = HeldRoles({P: Role.PREFILL, D: Role.DECODE})
    await switcher.place(None, (P, None), (D, None))

    switcher.forget(P)

    assert switcher.stale_handoff(P, D) is True
    assert switcher.engine_held is True


async def test_fixed_roles_never_switch_or_report_stale_handoffs():
    switcher = FixedRoles()

    await switcher.place(None, (P, None), (D, None))
    switcher.forget(P)

    assert (switcher.stale_handoff(P, D), await switcher.role(None, P)) == (False, None)
    assert switcher.engine_held is False


async def test_current_roles_leave_out_an_unreadable_or_unreported_engine():
    switcher = HeldRoles({P: Role.PREFILL}, broken=("http://x",))

    roles = await current_roles(switcher, None, {P: {"a": 1}, D: None, "http://x": None})

    assert roles == {P: (Role.PREFILL, {"a": 1})}


async def test_restore_roles_switches_producers_first_and_refreshes_stale_consumers():
    switcher = HeldRoles({D: Role.DECODE})

    await restore_roles(switcher, None, {D: (Role.DECODE, None), P: (Role.PREFILL, None)})

    assert switcher.switches == [(P, Role.PREFILL), (D, Role.PREFILL), (D, Role.DECODE)]


async def test_restore_roles_raises_every_failure_after_the_other_engines():
    switcher = HeldRoles(broken=("http://x", "http://y"))
    roles = {"http://x": (Role.DECODE, None), "http://y": (Role.PREFILL, None)}

    with pytest.raises(ValueError, match=r"http://y.*; http://x"):
        await restore_roles(switcher, None, roles | {D: (Role.DECODE, None)})

    assert switcher.roles == {D: Role.DECODE}
