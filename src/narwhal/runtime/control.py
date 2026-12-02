"""Router control at start: the lease a router runs with, and its claim or standby."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx

from .lease import LeaseError, LeaseOptions, RouterLease, new_holder
from .standby import (
    MAX_HANDOFF_AGE_S,
    PROBE_INTERVAL_S,
    TAKEOVER_AFTER,
    lease_renew_loop,
    standby_loop,
)

if TYPE_CHECKING:
    from ..serving.router.routing import NarwhalRouter

log = logging.getLogger("narwhal.app")


@dataclass(frozen=True)
class Standby:
    """The peer a standby router shadows, and when it takes over.

    `claim_first` makes the router try the lease at start and shadow `peer` only when it loses.
    """

    peer: str | None = None
    probe_interval_s: float | None = None
    takeover_after: int | None = None
    max_handoff_age_s: float | None = None
    transport: httpx.AsyncBaseTransport | None = None
    claim_first: bool = False

    def __post_init__(self) -> None:
        if self.claim_first and not self.peer:
            raise ValueError("claim_first needs standby_of, the peer to shadow after a lost claim")


def router_lease(
    lease: RouterLease | None,
    options: LeaseOptions,
    standby: Standby,
    router_id: str,
    token: str,
) -> RouterLease | None:
    """Return the given lease, or the one `options` name.

    Raise ValueError for conflicting lease arguments, or a lease or standby timing out of range.
    """
    if lease is not None and options.shared:
        raise ValueError("give one of lease, lease_path, kubernetes_lease and lease_url")
    if lease is not None and options.witness is not None:
        raise ValueError("lease_witness requires lease_path")
    if standby.peer and lease is None and not options.shared:
        raise ValueError(
            "automatic standby takeover requires a shared lease_path, a kubernetes_lease or a "
            "lease_url"
        )
    if lease is None:
        options.check()
    for name, value in (
        ("lease_renew_interval_s", options.renew_interval_s),
        ("standby_probe_interval_s", standby.probe_interval_s),
        ("standby_max_handoff_age_s", standby.max_handoff_age_s),
    ):
        if value is not None and not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
    if options.renew_interval_s <= 0:
        raise ValueError("lease_renew_interval_s must be positive")
    if standby.max_handoff_age_s is not None and standby.max_handoff_age_s <= 0:
        raise ValueError("standby_max_handoff_age_s must be positive")
    if standby.probe_interval_s is not None and standby.probe_interval_s <= 0:
        raise ValueError("standby_probe_interval_s must be positive")
    if standby.takeover_after is not None and standby.takeover_after < 1:
        raise ValueError("standby_takeover_after must be at least 1")
    return lease if lease is not None else options.build(new_holder(router_id), token)


async def take_control(
    router: NarwhalRouter,
    standby: Standby,
    *,
    renew_interval_s: float,
    token: str,
    on_lost: Callable[[], None],
) -> list[asyncio.Task[None]]:
    """Claim `router.lease`, or shadow the standby's peer, and start the loops that keep either.

    Returns the started tasks in the order to cancel them. A router that claims the lease waits
    out any unseen holder's lease before it returns.
    """
    lease: RouterLease | None = router.lease
    tasks: list[asyncio.Task[None]] = []
    claimed = False
    if lease is not None:
        if standby.peer and not standby.claim_first:
            router.standby = True
        else:
            claimed = _claim(router, lease, standby.peer)
        renewal = asyncio.create_task(lease_renew_loop(router, renew_interval_s, on_lost=on_lost))
        if claimed and (delay := lease.serving_delay()):
            # The lease may have had a holder this router never saw; its renewals go on.
            log.warning(
                "claimed epoch %d; waiting %.1fs for any unseen holder's lease to lapse",
                lease.epoch,
                delay,
            )
            await asyncio.sleep(delay)
    if standby.peer and not claimed:
        if lease is None:
            raise ValueError("automatic standby takeover requires a shared lease")
        router.standby = True
        tasks.append(
            asyncio.create_task(
                standby_loop(
                    router,
                    standby.peer,
                    lease,
                    probe_interval_s=standby.probe_interval_s or PROBE_INTERVAL_S,
                    takeover_after=standby.takeover_after or TAKEOVER_AFTER,
                    max_handoff_age_s=standby.max_handoff_age_s or MAX_HANDOFF_AGE_S,
                    transport=standby.transport,
                    token=token,
                )
            )
        )
    if lease is not None:
        tasks.append(renewal)
    return tasks


def _claim(router: NarwhalRouter, lease: RouterLease, peer: str | None) -> bool:
    try:
        claimed = lease.claim()
    except LeaseError as exc:
        if not peer:
            router.failover_blocked = f"lease unavailable: {exc}"
        log.warning("could not claim the lease at start: %s", exc)
        claimed = False
    if claimed:
        router.lease_epoch = lease.epoch
        router.lease_holder = lease.holder
        return True
    router.standby = True
    if not peer:
        router.failover_blocked = router.failover_blocked or "lease held by another router"
    else:
        log.warning("another router claimed the lease first; shadowing %s", peer)
    return False
