"""KV handoff time bounds of each engine."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter


def handoff_bound(router: NarwhalRouter, iid: str) -> float | None:
    """Seconds within which decode must take the KV of an engine after prefill, or None."""
    lease = router.kv_leases.get(iid)
    return None if lease is None else router.engines.kv.handoff_bound(lease)


def first_token_limit(router: NarwhalRouter, iid: str, *, until: float | None = None) -> float:
    """First-token timeout for a decode leg, plus resident lent prefill (0 stays unbounded)."""
    limit = router.cfg.first_token_timeout_s
    if not limit:
        return limit
    limit += router.monitor.lent_prefill_s(iid)
    if until is None:
        return limit
    # Admission priced a wait for a decode seat, so the leg may wait until the TTFT deadline.
    return max(limit, until - router._clock())


def snapshot(router: NarwhalRouter) -> dict[str, Any]:
    """KV lease, renewal margin and handoff bound of each engine."""
    rows: dict[str, Any] = {}
    for iid in sorted(router.monitor.instances):
        lease = router.kv_leases.get(iid)
        bound = handoff_bound(router, iid)
        rows[iid] = {
            "kv_lease_s": lease,
            "renewal_s": None if lease is None or bound is None else int(lease - bound),
            "bound_s": bound,
        }
    return rows
