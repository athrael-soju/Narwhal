"""Lease-fenced warm-standby polling and takeover."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import httpx

from ..contracts import ContractVersionError
from ..profiling.calibration import verify_calibration
from ..profiling.membership import engine_set_problem
from . import state as handoff_state
from .lease import LeaseError, RouterLease

if TYPE_CHECKING:
    from ..serving.router.routing import NarwhalRouter


log = logging.getLogger("narwhal.standby")

PROBE_INTERVAL_S = 0.25
TAKEOVER_AFTER = 4
MAX_HANDOFF_AGE_S = 30.0
# The status a router exits with once it lost its lease, so that its supervisor restarts it.
LEASE_LOST_EXIT = 3
# The longest wait between reads of an unreachable lease store by a fenced router.
STORE_RETRY_MAX_S = 5.0


def controls_fleet(router: NarwhalRouter) -> bool:
    """Return whether this process owns the active router lease."""
    lease: RouterLease | None = router.lease
    return not router.standby and (lease is None or lease.valid())


def control_ready(router: NarwhalRouter) -> bool:
    """Return whether router control is ready, independent of backend availability."""
    return (
        controls_fleet(router)
        # Degraded monitoring counts as a missed standby probe while the primary holds its lease.
        and not router.monitoring_degraded
    )


def lease_role(router: NarwhalRouter) -> str:
    """Return `active`, `standby` or `fenced`, the lease role `/health` and `/metrics` report.

    A router is fenced while a failover block holds it or its own lease has lapsed.
    """
    lease: RouterLease | None = router.lease
    lapsed = not router.standby and lease is not None and not lease.valid()
    if router.failover_blocked or lapsed:
        return "fenced"
    return "standby" if router.standby else "active"


def refusals_retried(router: NarwhalRouter) -> bool:
    """Return whether the load balancer can retry this router's refusals on a live lease holder.

    Only a standby whose last probe found its primary controlling the fleet knows of one. Every
    other router counts a request it refuses as a client outcome, because no other router may
    take the retry.
    """
    return router.standby and router.primary_seen


def ready(router: NarwhalRouter) -> bool:
    """Return whether this process may admit new traffic."""
    return (
        control_ready(router)
        and router.lifecycle.identities_ready
        and not router.lifecycle_blocked
        and bool(router.scheduler.live_instances())
    )


async def lease_renew_loop(
    router: NarwhalRouter,
    interval_s: float,
    *,
    on_lost: Callable[[], None] | None = None,
) -> None:
    """Renew owned epochs and fence the router on any renewal failure.

    A renewal runs in a worker thread, so a slow lease store never stalls serving. The router's
    fence does not wait for it: `valid()` lapses on the lease's own deadline.

    A renewal that does not land before the renew deadline, as when the lease store stalls,
    fences the router. Once the store answers a read again, the router claims the lease. When
    the store still holds this router's own epoch, no other router controlled the fleet in
    between, so its scheduler, lifecycle and recovery state are still the fleet's, and it
    serves again at that epoch.

    Otherwise another router may have controlled the fleet, and a fenced router never controls
    it again in this process: its state is what it had as the holder, which a standby's
    takeover does not rebuild. It releases a new epoch its claim took, sets `exit_status` to
    `LEASE_LOST_EXIT` and calls `on_lost`, which stops the server. The kubelet or systemd starts
    it again, as the standby of its peer.
    """
    lease = router.lease
    if lease is None:
        raise ValueError("lease renewal requires a configured lease")
    while True:
        await asyncio.sleep(interval_s)
        if not lease.owned:
            continue
        if hasattr(lease, "held"):
            # A Kubernetes Lease carries the engines the holder keeps out of placement, so
            # the fleet controller counts only the engines that serve.
            lease.held = router.lifecycle.held_out() if not router.standby else {}
        if await asyncio.to_thread(lease.renew):
            router.lease_epoch = lease.epoch
            router.lease_holder = lease.holder
            continue
        epoch = lease.epoch
        router.standby = True
        router.lease_lost = True
        router.failover_blocked = "lease renewal failed"
        log.error("router fenced: lease renewal failed for epoch %d", epoch)
        kept = None
        while kept is None:
            await _lease_store_answers(lease, interval_s)
            kept = await _kept(lease, epoch)
        if kept:
            router.lease_lost = False
            router.failover_blocked = ""
            router.standby = False
            log.warning(
                "router fenced at epoch %d serves again: the lease store answers again and "
                "still holds this router's epoch, so no other router controlled the fleet",
                epoch,
            )
            continue
        router.exit_status = LEASE_LOST_EXIT
        log.error(
            "router fenced at epoch %d: the lease store answers again; exiting with status %d "
            "so that its supervisor starts it again as the standby",
            lease.epoch,
            LEASE_LOST_EXIT,
        )
        if on_lost is not None:
            on_lost()
        return


async def _kept(lease: RouterLease, epoch: int) -> bool | None:
    """Claim the lease again after a fence at `epoch`, and return whether the claim kept that
    very epoch: the store still held this router's own lease, so no other router held it. A
    claim that took a new epoch is released, since the holders between are unknown. A claim
    the store did not answer returns None, to wait for the store again."""
    try:
        claimed = await asyncio.to_thread(lease.claim)
    except (LeaseError, OSError) as exc:
        log.warning("router fenced: the claim of its own lease failed: %s", exc)
        return None
    if claimed and lease.epoch == epoch:
        return True
    if claimed:
        await asyncio.to_thread(lease.release)
    return False


async def _lease_store_answers(lease: RouterLease, interval_s: float) -> None:
    """Return once a read of the lease succeeds, trying again every `interval_s` for the
    lease's lifetime, while the store may still hold this router's epoch, and then with
    backoff to `STORE_RETRY_MAX_S` between reads."""
    delay = interval_s
    waiting = False
    steady_until = time.monotonic() + float(getattr(lease, "ttl_s", 0.0))
    while True:
        try:
            await asyncio.to_thread(lease.read)
        except (LeaseError, OSError) as exc:
            if not waiting:
                waiting = True
                log.warning("router fenced: waiting for the lease store to answer: %s", exc)
        else:
            return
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
    """Whether the pair starts cold: the lease is absent, or it expired longer ago than a
    handoff stays fresh, so no router of the pair can hold state worth taking over.

    A standby applies this while its own handoff is stale, so a pair that stopped together,
    both as standbys, elects a primary. Only a lease whose `cold_start` is true takes it. On a
    Kubernetes Lease every claim is a conditional update, and its expiry is this router's own
    estimate, from when it first saw the Lease unchanged, so a holder still renewing never
    reads as cold. On a witness lease the witness decides every claim, and reports the expiry
    on its own clock. A lease file never does; its first start follows `--first-start-primary`.
    """
    if not getattr(lease, "cold_start", False):
        return False
    record = lease.read()
    return record is None or time.time() - record.expires_at > max_age_s


async def _takeover_problem(router: NarwhalRouter, report: handoff_state.HandoffReport) -> str:
    """Return why the router cannot serve the engine set the handoff left it, or "".

    The startup checks covered `router.checked_engines`. When the takeover serves another set, or
    the startup profile check allowed extra profiles, the calibration and profile-set checks run
    again over the served set. Ejected and draining engines are not read; recovery probes them.
    """
    served = tuple(router.membership.ids)
    if served == router.checked_engines and router.checked_exact:
        return ""
    exact = not report.membership_adopted
    if problem := engine_set_problem(router.profiles, served, "served", exact=exact):
        return problem
    if served == router.checked_engines:
        # The startup calibration check covered this set.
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
    """Shadow an active primary and claim its expired lease before takeover.

    A valid primary lease blocks takeover even when the primary HTTP path is lost. Once the loop
    ends, for any reason, no probe vouches for the primary, so the router counts its refusals as
    client outcomes again. The standby accepts only a handoff signed under the control `token`
    the pair shares, and not one older than the last it accepted or `max_handoff_age_s`.
    """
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
    """Probe the primary and take over once it misses `takeover_after` probes in a row."""
    try:
        doc = handoff_state.load(router.cfg.state_path)
    except ValueError as exc:
        # A handoff an earlier release saved here is no takeover state, and must not end the loop.
        log.warning("ignoring the saved handoff at %s: %s", router.cfg.state_path, exc)
        doc = None
    # The time of the newest handoff this loop accepted; an older one is a replay.
    accepted_at = float("-inf")
    # The reason the last handoff was refused, logged once per change.
    refused = ""
    # The reason, when the last refusal found the primary on an incompatible release.
    incompatible = ""
    misses = 0
    # The block a failed takeover attempt set while the loop keeps shadowing, or "".
    transient = ""
    last_good = time.monotonic()
    async with httpx.AsyncClient(timeout=probe_interval_s * 0.8, transport=transport) as client:
        while True:
            try:
                readiness = await client.get(f"{primary}/ready")
                if readiness.status_code == 503:
                    status = readiness.json()
                    if not isinstance(status, dict) or status.get("control_ready") is not True:
                        readiness.raise_for_status()
                else:
                    readiness.raise_for_status()
                response = await client.get(f"{primary}/narwhal/handoff")
                response.raise_for_status()
                fresh = _current(
                    handoff_state.verified(
                        response.content,
                        response.headers.get(handoff_state.SIGNATURE_HEADER),
                        token,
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
                doc, misses, refused, incompatible = fresh, 0, "", ""
                accepted_at = float(fresh["at"])
                router.primary_seen = True
                last_good = time.monotonic()
                if router.failover_blocked == transient:
                    # Shadowing resumed, so the standby can take over again.
                    router.failover_blocked = transient = ""
                with contextlib.suppress(OSError):
                    handoff_state.write(router.cfg.state_path, doc)

            if misses >= takeover_after:
                fresh_handoff = _fresh(doc, max_handoff_age_s)
                try:
                    cold = not fresh_handoff and await asyncio.to_thread(
                        _cold, lease, max_handoff_age_s
                    )
                    if not (fresh_handoff or cold):
                        # Name a primary on an incompatible release. Behind one, a standby on a
                        # lease file never serves: it never starts the pair cold (see `_cold`).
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
                        await _take_control(
                            router, lease, None if cold else doc, misses=misses, last_good=last_good
                        )
                        return
            await asyncio.sleep(probe_interval_s)


def _current(doc: dict[str, Any], accepted_at: float, max_age_s: float) -> dict[str, Any]:
    """Return a signed handoff `doc` unless it predates the last accepted one or is stale."""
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
) -> None:
    """Serve on the lease this standby just claimed, from the handoff `doc`, or, on a cold
    start, from the router's own configuration. Any check that fails leaves it a blocked
    standby and releases the lease."""
    try:
        report = handoff_state.HandoffReport(applied=False, why="cold start")
        if doc is None and not getattr(lease, "cold_start", False):
            # Only a conditional claim may serve without the previous epoch's handoff.
            router.failover_blocked = "no handoff after lease claim"
            return
        if doc is not None:
            previous_epoch = int(doc.get("epoch", 0))
            if previous_epoch != lease.epoch - 1:
                router.failover_blocked = (
                    f"handoff epoch {previous_epoch} cannot precede claimed epoch {lease.epoch}"
                )
                return
        if delay := lease.serving_delay():
            # The claim may hide a holder this router never saw.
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
                return
        if problem := await _takeover_problem(router, report):
            router.failover_blocked = problem
            return
        if not lease.valid():
            router.failover_blocked = "lease expired while applying handoff"
            return
        router.lease_epoch = lease.epoch
        router.lease_holder = lease.holder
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
        if not lease.valid():
            router.standby = True
            router.failover_blocked = "lease expired during identity validation"
            return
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
    finally:
        if router.standby:
            await asyncio.to_thread(lease.release)
