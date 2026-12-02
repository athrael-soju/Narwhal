"""The router's start checks: the saved handoff, first-token calibration and the engine set."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ..profiling.calibration import verify_calibration
from ..profiling.membership import engine_set_problem, generation_problems
from ..runtime import state as handoff_state

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter

log = logging.getLogger("narwhal.app")


async def check_startup(router: NarwhalRouter, *, standby: bool) -> None:
    """Apply a saved handoff, then raise RuntimeError when the router must not start.

    A standby applies no handoff, and its profile store may hold engines that joined on the
    primary.
    """
    cfg = router.cfg
    transport = router.lifecycle_transport
    adopted = False
    if cfg.resume and not standby:
        handoff = handoff_state.apply(router, handoff_state.load(cfg.state_path))
        adopted = handoff.membership_adopted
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
    # The takeover refuses extra profiles unless it adopts a membership that holds them.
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
