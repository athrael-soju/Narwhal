"""Router lease roles, lease renewal and standby takeover."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import httpx

from ..contracts import ContractVersionError
from ..engines.fence import StaleLeaseEpoch
from ..profiling.calibration import verify_calibration
from ..profiling.membership import engine_set_problem
from . import control_token
from . import state as handoff_state
from .fencing import announce_epoch
from .lease import LeaseError, LeaseRecord, RouterLease

if TYPE_CHECKING:
    from ..serving.router.routing import NarwhalRouter


log = logging.getLogger("narwhal.standby")

PROBE_INTERVAL_S = 0.25
TAKEOVER_AFTER = 4
MAX_HANDOFF_AGE_S = 30.0
LEASE_LOST_EXIT = 3
STORE_RETRY_MAX_S = 5.0
IDENTITY_POLL_S = 0.05


def controls_fleet(router: NarwhalRouter) -> bool:
    """Whether the router is the primary with a valid lease."""
    lease: RouterLease | None = router.lease
    return not router.standby and (lease is None or lease.valid())


def control_ready(router: NarwhalRouter) -> bool:
    """Whether the router controls the fleet and its monitoring loop is healthy."""
    return controls_fleet(router) and not router.monitoring_degraded


def lease_role(router: NarwhalRouter) -> str:
    """Lease role of the router: active, standby or fenced."""
    lease: RouterLease | None = router.lease
    lapsed = not router.standby and lease is not None and not lease.valid()
    if router.failover_blocked or lapsed:
        return "fenced"
    return "standby" if router.standby else "active"


def refusals_retried(router: NarwhalRouter) -> bool:
    """Whether the router is a standby with a live primary that takes the requests it refuses."""
    return router.standby and router.primary_seen


def ready(router: NarwhalRouter) -> bool:
    """Whether the router controls the fleet and has a verified engine to serve with."""
    return (
        control_ready(router)
        and router.lifecycle.identities_ready
        and not router.lifecycle_blocked
        and bool(router.scheduler.live_instances())
    )


async def await_identities(router: NarwhalRouter) -> None:
    """Wait, up to one engine health timeout, while the primary validates engine identities."""
    deadline = time.monotonic() + router.cfg.health_timeout_s
    while (
        controls_fleet(router)
        and not router.lifecycle.identities_ready
        and not router.stopping
        and time.monotonic() < deadline
    ):
        await asyncio.sleep(IDENTITY_POLL_S)


async def lease_renew_loop(
    router: NarwhalRouter,
    interval_s: float,
    *,
    on_lost: Callable[[], None] | None = None,
) -> None:
    """Renew the lease until it is lost, then fence the router and set its exit status."""
    lease = router.lease
    if lease is None:
        raise ValueError("lease renewal requires a configured lease")
    try:
        await _renew_until_lost(router, lease, interval_s)
        if router.stopping and not router.lease_lost:
            return
        why = "the router no longer holds the lease"
    except Exception:
        log.exception("router fenced: lease renewal stopped on an error")
        router.standby = True
        router.lease_lost = True
        router.failover_blocked = "lease renewal failed"
        why = "lease renewal stopped"
    router.exit_status = LEASE_LOST_EXIT
    log.error(
        "router fenced at epoch %d: %s; exiting with status %d so that its supervisor starts it "
        "again as the standby",
        lease.epoch,
        why,
        LEASE_LOST_EXIT,
    )
    if on_lost is not None:
        on_lost()


def lease_refused(router: NarwhalRouter, refusal: StaleLeaseEpoch) -> None:
    """Fence a router whose write a sidecar refused for a stale lease epoch, and set its exit."""
    if router.lease_lost:
        return
    router.standby = True
    router.lease_lost = True
    router.failover_blocked = str(refusal)
    router.exit_status = LEASE_LOST_EXIT
    log.error(
        "router fenced at epoch %d: %s; exiting with status %d so that its supervisor starts it "
        "again as the standby",
        refusal.epoch,
        refusal,
        LEASE_LOST_EXIT,
    )
    if router.on_lease_lost is not None:
        router.on_lease_lost()


async def _renew_until_lost(router: NarwhalRouter, lease: RouterLease, interval_s: float) -> None:
    """Renew the lease every interval, and return once another router holds it."""
    while True:
        await asyncio.sleep(interval_s)
        if not lease.owned:
            continue
        if hasattr(lease, "held"):
            lease.held = router.lifecycle.held_out() if not router.standby else {}
        try:
            renewed = await asyncio.to_thread(lease.renew)
        except Exception:
            log.exception("lease renewal raised an error")
            renewed = False
        if renewed:
            router.lease_epoch = lease.epoch
            router.lease_holder = lease.holder
            continue
        if router.stopping:
            # The standby requires its claimed epoch to be one above the epoch in its last
            # handoff. A claim here would advance the lease again and invalidate that check.
            return
        if router.standby or router.taking_over:
            # The takeover checks the lease itself, and a router that does not control the fleet
            # takes control only through a takeover.
            continue
        epoch = lease.epoch
        router.standby = True
        router.lease_lost = True
        router.failover_blocked = "lease renewal failed"
        log.error("router fenced: lease renewal failed for epoch %d", epoch)
        kept = None
        while kept is None:
            record = await _lease_store_answers(lease, interval_s)
            kept = await _kept(lease, epoch, record)
        if not kept:
            return
        router.lease_epoch = lease.epoch
        router.lease_holder = lease.holder
        router.lease_lost = False
        router.failover_blocked = ""
        router.standby = False
        log.warning(
            "router fenced at epoch %d serves again at epoch %d: the lease store answers "
            "again, and no other router claimed the lease meanwhile",
            epoch,
            lease.epoch,
        )


async def _kept(lease: RouterLease, epoch: int, record: LeaseRecord | None) -> bool | None:
    """Whether the fenced router took its lease back, or None when the lease store failed again."""
    if record is None or record.holder != lease.holder or record.epoch != epoch:
        return False
    try:
        claimed = await asyncio.to_thread(lease.claim)
    except (LeaseError, OSError) as exc:
        log.warning("router fenced: the claim of its own lease failed: %s", exc)
        return None
    if claimed and lease.epoch in (epoch, epoch + 1):
        return True
    if claimed:
        await asyncio.to_thread(lease.release)
    return False


async def _lease_store_answers(lease: RouterLease, interval_s: float) -> LeaseRecord | None:
    """Lease record read once the lease store answers again."""
    delay = interval_s
    waiting = False
    steady_until = time.monotonic() + float(getattr(lease, "ttl_s", 0.0))
    while True:
        try:
            return await asyncio.to_thread(lease.read)
        except (LeaseError, OSError) as exc:
            if not waiting:
                waiting = True
                log.warning("router fenced: waiting for the lease store to answer: %s", exc)
        await asyncio.sleep(delay)
        if time.monotonic() >= steady_until:
            delay = min(delay * 2, max(interval_s, STORE_RETRY_MAX_S))


def _fresh(doc: dict[str, Any] | None, max_age_s: float) -> bool:
    if doc is None:
        return False
    try:
        age = max(0.0, time.time() - float(doc["at"]))
    except (KeyError, TypeError, ValueError):
        return False
    return age <= max_age_s


def _cold(lease: RouterLease, max_age_s: float) -> bool:
    """Whether the lease store allows a cold start and holds no recent lease."""
    if not getattr(lease, "cold_start", False):
        return False
    record = lease.read()
    return record is None or time.time() - record.expires_at > max_age_s


async def _takeover_problem(router: NarwhalRouter, report: handoff_state.HandoffReport) -> str:
    """Reason the standby cannot serve the engine set it takes over, or an empty string."""
    served = tuple(router.membership.ids)
    if served == router.checked_engines and router.checked_exact:
        return ""
    exact = not report.membership_adopted
    if problem := engine_set_problem(router.profiles, served, "served", exact=exact):
        return problem
    if served == router.checked_engines:
        router.checked_exact = True
        return ""
    scheduler = router.scheduler
    live = {iid for iid in served if iid not in scheduler.ejected and iid not in scheduler.draining}
    try:
        calibration = await verify_calibration(
            router.cfg,
            engines=router.membership.specs,
            live=live,
            transport=router.lifecycle_transport,
        )
    except Exception as exc:
        return f"first-token calibration check failed: {type(exc).__name__}: {exc}"
    if calibration.status == "rejected":
        return "; ".join(calibration.problems)
    router.first_token_calibration = calibration
    router.checked_engines = served
    router.checked_exact = True
    return ""


async def standby_loop(
    router: NarwhalRouter,
    primary: str,
    lease: RouterLease,
    *,
    probe_interval_s: float = PROBE_INTERVAL_S,
    takeover_after: int = TAKEOVER_AFTER,
    max_handoff_age_s: float = MAX_HANDOFF_AGE_S,
    transport: httpx.AsyncBaseTransport | None = None,
    token: str,
) -> None:
    """Shadow the primary and take control of the fleet when it stops answering."""
    try:
        await _shadow(
            router,
            primary,
            lease,
            probe_interval_s=probe_interval_s,
            takeover_after=takeover_after,
            max_handoff_age_s=max_handoff_age_s,
            transport=transport,
            token=token,
        )
    except Exception as exc:
        log.exception("standby polling stopped on an error")
        router.failover_blocked = f"standby polling stopped: {type(exc).__name__}: {exc}"
    finally:
        router.primary_seen = False


async def _shadow(
    router: NarwhalRouter,
    primary: str,
    lease: RouterLease,
    *,
    probe_interval_s: float,
    takeover_after: int,
    max_handoff_age_s: float,
    transport: httpx.AsyncBaseTransport | None,
    token: str,
) -> None:
    try:
        doc = handoff_state.load(router.cfg.state_path)
    except ValueError as exc:
        log.warning("ignoring the saved handoff at %s: %s", router.cfg.state_path, exc)
        doc = None
    accepted_at = float("-inf")
    refused = ""
    failed_status = 0
    incompatible = ""
    earlier_holder = ""
    misses = 0
    transient = ""
    lapsed: int | None = None
    last_good = time.monotonic()
    async with httpx.AsyncClient(
        timeout=probe_interval_s * 0.8, transport=transport, headers=control_token.headers(token)
    ) as client:
        while True:
            try:
                readiness = await client.get(f"{primary}/ready")
                if readiness.status_code == 503:
                    status = readiness.json()
                    if not isinstance(status, dict) or status.get("control_ready") is not True:
                        readiness.raise_for_status()
                else:
                    readiness.raise_for_status()
                nonce = handoff_state.new_nonce()
                response = await client.get(
                    f"{primary}/narwhal/handoff", headers={handoff_state.NONCE_HEADER: nonce}
                )
                if response.is_error and response.status_code != failed_status:
                    failed_status = response.status_code
                    log.warning("handoff request failed: HTTP %d", failed_status)
                response.raise_for_status()
                fresh = _current(
                    handoff_state.verified(
                        response.content,
                        response.headers.get(handoff_state.SIGNATURE_HEADER),
                        token,
                        nonce,
                    ),
                    accepted_at,
                    max_handoff_age_s,
                )
                shared = await asyncio.to_thread(lease.read)
                if (
                    shared is None
                    or shared.holder != fresh.get("holder")
                    or shared.epoch != fresh.get("epoch")
                    or shared.expires_at <= time.time()
                ):
                    raise LeaseError("primary handoff does not own the shared lease")
            except ContractVersionError:
                raise
            except handoff_state.HandoffRefused as exc:
                misses += 1
                router.primary_seen = False
                incompatible = (
                    str(exc) if isinstance(exc, handoff_state.HandoffIncompatible) else ""
                )
                if str(exc) != refused:
                    refused = str(exc)
                    log.log(
                        logging.ERROR if incompatible else logging.WARNING,
                        "refused the primary's handoff: %s",
                        exc,
                    )
            except (httpx.HTTPError, LeaseError, ValueError):
                misses += 1
                router.primary_seen = False
            else:
                if handoff_state.earlier_release(fresh) and fresh["holder"] != earlier_holder:
                    earlier_holder = fresh["holder"]
                    log.warning(
                        "the primary %s runs an earlier release and signs its handoff over no "
                        "nonce; the standby refuses a replayed handoff from it only by its age, "
                        "its order and the lease; upgrade the primary",
                        earlier_holder,
                    )
                doc, misses, refused, incompatible, failed_status = fresh, 0, "", "", 0
                lapsed = None
                accepted_at = float(fresh["at"])
                router.primary_seen = True
                last_good = time.monotonic()
                if router.failover_blocked == transient:
                    router.failover_blocked = transient = ""
                with contextlib.suppress(OSError):
                    await handoff_state.publish(router, doc)

            if misses >= takeover_after:
                fresh_handoff = _fresh(doc, max_handoff_age_s)
                try:
                    cold = not fresh_handoff and await asyncio.to_thread(
                        _cold, lease, max_handoff_age_s
                    )
                    if not (fresh_handoff or cold):
                        router.failover_blocked = transient = (
                            f"no fresh handoff: {incompatible}"
                            if incompatible
                            else "no fresh handoff"
                        )
                        claimed = False
                    else:
                        claimed = await asyncio.to_thread(lease.claim)
                except LeaseError as exc:
                    router.failover_blocked = transient = f"lease unavailable: {exc}"
                else:
                    if claimed:
                        if await _take_control(
                            router,
                            lease,
                            None if cold else doc,
                            misses=misses,
                            last_good=last_good,
                            lapsed=lapsed,
                        ):
                            return
                        lapsed = lease.epoch
                        transient = router.failover_blocked
                        log.warning("takeover at epoch %d stopped: %s", lapsed, transient)
            await asyncio.sleep(probe_interval_s)


def _current(doc: dict[str, Any], accepted_at: float, max_age_s: float) -> dict[str, Any]:
    """Handoff document, refused when it predates the accepted one or exceeds the maximum age."""
    at = doc.get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        raise handoff_state.HandoffRefused("handoff has no time")
    if at < accepted_at:
        raise handoff_state.HandoffRefused(
            f"handoff from {at:.3f} predates the one accepted from {accepted_at:.3f}"
        )
    if abs(time.time() - at) > max_age_s:
        raise handoff_state.HandoffRefused(
            f"handoff is {time.time() - at:.1f}s old, more than {max_age_s:g}s"
        )
    return doc


async def _take_control(
    router: NarwhalRouter,
    lease: RouterLease,
    doc: dict[str, Any] | None,
    *,
    misses: int,
    last_good: float,
    lapsed: int | None = None,
) -> bool:
    """Apply the handoff, check the engine identities and start serving as the primary.

    Return False when the lease lapsed meanwhile, so that the standby can try again. `lapsed` is
    the epoch of such an earlier try with the same handoff.
    """
    router.taking_over = True
    try:
        report = handoff_state.HandoffReport(applied=False, why="cold start")
        if doc is None and not getattr(lease, "cold_start", False):
            router.failover_blocked = "no handoff after lease claim"
            return True
        if doc is not None:
            previous_epoch = int(doc.get("epoch", 0))
            if lease.epoch - 1 != previous_epoch and (
                lapsed is None or lease.epoch not in (lapsed, lapsed + 1)
            ):
                router.failover_blocked = (
                    f"handoff epoch {previous_epoch} cannot precede claimed epoch {lease.epoch}"
                )
                return True
        if delay := lease.serving_delay():
            log.warning(
                "claimed epoch %d; waiting %.1fs for any unseen holder's lease to lapse",
                lease.epoch,
                delay,
            )
            await asyncio.sleep(delay)
        if doc is not None:
            report = handoff_state.apply(router, doc)
            if not report.applied:
                router.failover_blocked = report.why
                return True
        if problem := await _takeover_problem(router, report):
            router.failover_blocked = problem
            return True
        if not lease.valid():
            router.failover_blocked = "lease expired while applying handoff"
            return False
        router.lease_epoch = lease.epoch
        router.lease_holder = lease.holder
        if problem := await announce_epoch(router):
            router.failover_blocked = problem
            return True
        from .lifecycle.identity import allow_profile_recovery, check_process_identities

        router.lifecycle.identities_ready = False
        router.controller.clear_prefill_risk()
        router.controller.clear_decode_risk()
        router.control_wakeup.clear()
        router.standby = False
        try:
            if router.cfg.engine_contract is None:
                for instance in router.scheduler.live_instances():
                    await allow_profile_recovery(router, instance.iid)
                router.lifecycle.identities_ready = True
            else:
                await check_process_identities(router)
        except BaseException:
            router.standby = True
            router.failover_blocked = "identity validation interrupted"
            raise
        if router.lease_lost:
            return True
        if not lease.valid():
            router.standby = True
            router.failover_blocked = "lease expired during identity validation"
            return False
        router.failover_blocked = ""
        router.takeover_gap_s = time.monotonic() - last_good
        if doc is None:
            log.warning(
                "COLD START: claimed epoch %d after %d failed probes with no fresh handoff; "
                "serving the configured engine set; %.2fs since last good answer",
                lease.epoch,
                misses,
                router.takeover_gap_s,
            )
        else:
            log.warning(
                "TAKEOVER: claimed epoch %d after %d failed probes; "
                "applied run %s with %d roles; %.2fs since last good answer",
                lease.epoch,
                misses,
                report.run,
                report.roles_applied,
                router.takeover_gap_s,
            )
        return True
    finally:
        router.taking_over = False
        if router.standby:
            await asyncio.to_thread(lease.release)
