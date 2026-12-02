"""The engine drain and readmission routes."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response

from ..runtime import state as handoff_state
from ..runtime.lifecycle.identity import capture_process_identities
from ..runtime.lifecycle.readmission import validate_readmission
from ..runtime.lifecycle.records import LifecycleError, ValidationOutcome
from ..runtime.standby import controls_fleet
from .schemas import DrainIn, ReadmitIn

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter

log = logging.getLogger("narwhal.app")

NOT_CONTROLLING = "this router does not control the fleet"


def lifecycle_error(router: NarwhalRouter, status_code: int, message: str) -> Response:
    """Return the lifecycle document with `message` as its error."""
    return JSONResponse(status_code=status_code, content=router.lifecycle.document(error=message))


def add_lifecycle_routes(
    app: FastAPI,
    router: NarwhalRouter,
    authenticated: dict[str, Any],
    diagnosable: dict[str, Any],
) -> None:
    """Add the lifecycle read, drain and readmit routes to `app`."""

    @app.get("/narwhal/lifecycle", summary="Engine drain and readmission state", **diagnosable)
    async def lifecycle() -> dict[str, Any]:
        return router.lifecycle.document()

    @app.post(
        "/narwhal/lifecycle/drain", summary="Remove engines from new placement", **authenticated
    )
    async def drain(action: DrainIn) -> Response:
        if not controls_fleet(router):
            return lifecycle_error(router, 503, NOT_CONTROLLING)
        engines = action.engines or (sorted(router.membership.ids) if action.wave else [])
        async with router.lifecycle.lock:
            if not controls_fleet(router):
                return lifecycle_error(router, 503, NOT_CONTROLLING)
            return await _drain(router, engines, action)

    @app.post(
        "/narwhal/lifecycle/readmit",
        summary="Validate and return engines to placement",
        **authenticated,
    )
    async def readmit(action: ReadmitIn) -> Response:
        if not controls_fleet(router):
            return lifecycle_error(router, 503, NOT_CONTROLLING)
        engines = action.engines or (sorted(router.membership.ids) if action.wave else [])
        async with router.lifecycle.lock:
            if not controls_fleet(router):
                return lifecycle_error(router, 503, NOT_CONTROLLING)
            return await _readmit(router, engines, wave=action.wave)


async def _drain(router: NarwhalRouter, engines: list[str], action: DrainIn) -> Response:
    cfg = router.cfg
    if cfg.engine_contract is None or cfg.contract_missing():
        # Readmission needs the contract, so a drain without one could never end.
        return lifecycle_error(
            router, 409, "draining an engine requires a complete engine_contract"
        )
    try:
        router.lifecycle.begin(
            engines, wave=action.wave, deadline_s=action.deadline_s, restart=action.restart
        )
    except LifecycleError as exc:
        return lifecycle_error(router, 409, str(exc))
    capture = [iid for iid in engines if router.lifecycle.records[iid].old_process_start is None]
    starts, failures = await capture_process_identities(
        cfg, capture, specs=router.membership.by_id(), transport=router.lifecycle_transport
    )
    failures = router.lifecycle.bind_drain_identities(capture, starts, failures)
    handoff_state.persist(router)
    if not controls_fleet(router):
        return lifecycle_error(router, 503, "router control was fenced during drain")
    if failures:
        return lifecycle_error(
            router, 503, "; ".join(f"{iid}: {detail}" for iid, detail in sorted(failures.items()))
        )
    return JSONResponse(content=router.lifecycle.document())


async def _readmit(router: NarwhalRouter, engines: list[str], *, wave: bool) -> Response:
    try:
        router.lifecycle.check_readmission(engines, wave=wave)
        router.lifecycle.mark_validating(engines)
    except LifecycleError as exc:
        return lifecycle_error(router, 409, str(exc))
    handoff_state.persist(router)
    try:
        outcome = await validate_readmission(
            router, engines, wave=wave, transport=router.lifecycle_transport
        )
    except Exception as exc:
        log.exception("engine readmission validation failed")
        outcome = ValidationOutcome()
        for iid in engines:
            outcome.fail(iid, f"validation raised {type(exc).__name__}: {exc}")
    if not controls_fleet(router):
        for iid in engines:
            outcome.fail(iid, "router control was fenced during validation")
        router.lifecycle.validation_failed(outcome)
        handoff_state.persist(router)
        return lifecycle_error(router, 503, "router control was fenced during validation")
    if outcome.passed and set(outcome.starts) == set(engines):
        router.lifecycle.readmitted(engines, outcome)
        handoff_state.persist(router)
        return JSONResponse(content=router.lifecycle.document())
    router.lifecycle.validation_failed(outcome)
    handoff_state.persist(router)
    return lifecycle_error(router, 409, "readmission validation failed")
