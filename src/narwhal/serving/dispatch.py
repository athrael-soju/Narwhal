"""Placement of requests on engines through the prefill and decode queues."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from ..runtime.standby import control_ready
from ..types import Instance, Phase, Request, Role
from .admission import AdmissionQueue
from .outcomes import RouterHeld
from .records import monitoring_degraded_reason
from .seats import decode_seats, prefill_seats

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter


def placement_hold(router: NarwhalRouter, phase: Phase) -> str:
    """Reason the router holds placement in a phase, or an empty string."""
    if router.lifecycle_blocked:
        return router.lifecycle_blocked
    if phase is Phase.PREFILL and (router.failover_blocked or not control_ready(router)):
        return (
            router.failover_blocked
            or monitoring_degraded_reason(router)
            or "standby: the primary router is serving"
        )
    return ""


class Dispatcher:
    """Prefill and decode queues that place each request on an engine with a free seat."""

    def __init__(self, router: NarwhalRouter) -> None:
        self.router = router
        self.queues = {
            phase: AdmissionQueue[Instance](
                router.max_concurrent, router.cfg.request_timeout_s, clock=router._clock
            )
            for phase in Phase
        }

    def notify(self) -> None:
        """Let the queued requests of both phases try to place."""
        for queue in self.queues.values():
            queue.notify()

    def wake_all(self) -> None:
        """Wake every queued request of both phases."""
        for queue in self.queues.values():
            queue.wake_all()

    async def place(
        self,
        request: Request,
        *,
        deadline: float,
        claim: Callable[[Instance], None],
        exclude: Callable[[], set[str]] | None = None,
        wait_s: float | None = None,
        check: Callable[[], float | None] | None = None,
    ) -> Instance:
        """Engine for a request, chosen once an engine of its phase has a free seat."""
        router = self.router
        phase = request.phase
        role = Role.PREFILL if phase is Phase.PREFILL else Role.DECODE
        seats = prefill_seats if phase is Phase.PREFILL else decode_seats

        def reserve() -> Instance | None:
            if placement_hold(router, phase):
                return None
            live = router.scheduler.live_instances()
            base = exclude() if exclude is not None else set()
            # Stale paths are judged before seat limits, so a request waits for a seat on a fresh
            # decode engine instead of taking a stale path.
            base = base | router.scheduler.stale_decode_engines(request, base)
            full = {
                inst.iid
                for inst in router.scheduler.role_pool(role, live)
                if (limit := seats(router, inst.iid))
                and len(inst.prefill if phase is Phase.PREFILL else inst.decode) >= limit
            }
            unusable = base | router.scheduler.decode_exclusion(request, base | full)

            def seated(pool: list[Instance]) -> set[str]:
                return {
                    inst.iid
                    for inst in pool
                    if not (limit := seats(router, inst.iid))
                    or len(inst.prefill if phase is Phase.PREFILL else inst.decode) < limit
                } - unusable

            scheduler = router.scheduler
            if phase is Phase.PREFILL and scheduler.prefill_on_decode:
                # Lending is weighed against every prefill engine, seated or not, and a request
                # whose choice has no free seat waits for one.
                scheduler.recheck_evidence(request, 0.0)
                pool = scheduler.prefill_pool(request, live)[0]
                candidates = seated(pool)
                if not candidates:
                    return None
                usable = {inst.iid for inst in pool} - unusable
                placed = scheduler.place(
                    request, exclude=set(router.monitor.instances) - usable, seated=candidates
                )
                if placed is None:
                    return None
                claim(placed)
                return placed
            if phase is not Phase.PREFILL:
                candidates = seated(scheduler.role_pool(role, live))
            else:
                candidates = seated(scheduler.prefill_pool(request, live)[0])
            if not candidates:
                return None
            excluded = set(router.monitor.instances) - candidates
            inst = scheduler.schedule(request, exclude=excluded)
            claim(inst)
            return inst

        def recheck() -> float | None:
            hold = placement_hold(router, phase)
            if hold:
                raise RouterHeld(hold)
            return check() if check is not None else None

        router.monitor.waiting[request.rid] = request
        try:
            return await self.queues[phase].acquire(
                reserve, deadline=deadline, wait_s=wait_s, check=recheck
            )
        finally:
            router.monitor.waiting.pop(request.rid, None)
