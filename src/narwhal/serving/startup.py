"""Checks that a router passes before it serves."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ..profiling.calibration import verify_calibration
from ..profiling.membership import engine_set_problem, generation_problems
from ..runtime import state as handoff_state
from ..scheduling.opening import open_split, opening_target

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter

log = logging.getLogger("narwhal.app")


async def check_startup(router: NarwhalRouter, *, standby: bool) -> None:
    """Apply a saved handoff, then verify the calibration, the profiles and their generations."""
    cfg = router.cfg
    transport = router.lifecycle_transport
    adopted = False
    if cfg.resume and not standby:
        handoff = handoff_state.apply(router, handoff_state.load(cfg.state_path))
        adopted = handoff.membership_adopted
        router.roles_restored = handoff.applied
        if not handoff.applied:
            log.info("no control-plane handoff applied: %s", handoff.why)
            if cfg.engine_contract is not None and cfg.state_path.exists():
                router.lifecycle.require_restart_wave(f"handoff rejected: {handoff.why}")
    calibration = await verify_calibration(
        cfg, engines=router.membership.specs, transport=transport
    )
    if calibration.status == "uncalibrated":
        log.warning(
            "first-token deadline is uncalibrated; run narwhal-check "
            "--calibrate-first-token and set engine.first_token_calibration_path"
        )
    elif calibration.status == "rejected":
        raise RuntimeError("; ".join(calibration.problems))
    else:
        log.info("%s", calibration.summary(cfg.first_token_timeout_s))
    router.first_token_calibration = calibration
    exact = not adopted and not standby
    if problem := engine_set_problem(
        router.profiles, router.membership.ids, "configured", exact=exact
    ):
        raise RuntimeError(problem)
    extra: str | None = None
    if not exact and not adopted:
        extra = engine_set_problem(router.profiles, router.membership.ids, "configured", exact=True)
        if extra:
            log.warning("standby profile store: %s", extra)
    router.checked_engines = tuple(router.membership.ids)
    router.checked_exact = exact or not extra
    failures = await generation_problems(
        cfg, router.profiles, router.membership.specs, transport=transport
    )
    if failures:
        raise RuntimeError("; ".join(failures))


def open_roles(router: NarwhalRouter) -> None:
    """Move engines to the opening split, unless a handoff restored their roles."""
    if router.roles_restored:
        return
    found = opening_target(router.scheduler, router.cfg.opening_prefill)
    if found is None:
        log.info("opening split: keeping the roles of the fleet file")
        return
    prefill, source = found
    reached = open_split(router.scheduler, prefill)
    log.info(
        "opening split: %d prefill engines from the %s, %d reached",
        prefill,
        "fleet file" if source == "configured" else "profiles",
        reached,
    )
