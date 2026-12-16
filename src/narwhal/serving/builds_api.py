"""HTTP routes that accept, promote and withdraw the next engine build."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response

from ..config import EngineSpec
from ..engines.attestation import read_contract
from ..runtime import state as handoff_state
from ..runtime.lifecycle.builds import (
    accept_build,
    builds_document,
    engines_problem,
    promote_build,
    withdraw_build,
)
from ..runtime.lifecycle.join import JoinOutcome, join_pair
from ..runtime.lifecycle.records import LifecycleError
from ..runtime.standby import controls_fleet
from .engines_api import candidate_spec, membership_document
from .schemas import EngineBuildIn, EngineBuildsOut, EnginePairIn, EngineSpecIn, MembershipOut

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter

NOT_CONTROLLING = "this router does not control the fleet"


def _reply(router: NarwhalRouter, status_code: int, error: str = "") -> Response:
    return JSONResponse(status_code=status_code, content=builds_document(router, error=error))


def _pair_reply(
    router: NarwhalRouter,
    status_code: int,
    error: str = "",
    pair: list[JoinOutcome] | None = None,
) -> Response:
    return JSONResponse(
        status_code=status_code, content=membership_document(router, error=error, pair=pair)
    )


def _pair_entry(entry: EngineSpecIn, role: str) -> EngineSpec | str:
    """Engine entry of one engine of a pair join in its role, or the problem with it."""
    raw = entry.model_dump(exclude_unset=True)
    if raw.get("role", role) != role:
        return f"{role}.role is {raw['role']}; leave it unset or set it to {role}"
    return candidate_spec({**raw, "role": role}, role)


def add_build_routes(
    app: FastAPI,
    router: NarwhalRouter,
    controlled: dict[str, Any],
    authenticated: dict[str, Any],
) -> None:
    """Add the /narwhal/engine-builds routes to the application."""
    responses = {
        **authenticated["responses"],
        409: {"model": EngineBuildsOut},
        503: {"model": EngineBuildsOut},
    }
    changed = {
        "response_model": EngineBuildsOut,
        "dependencies": authenticated["dependencies"],
        "responses": responses,
    }

    async def change(action: Callable[[], None]) -> Response:
        if not controls_fleet(router):
            return _reply(router, 503, NOT_CONTROLLING)
        async with router.lifecycle.lock:
            if not controls_fleet(router):
                return _reply(router, 503, NOT_CONTROLLING)
            try:
                action()
            except LifecycleError as exc:
                return _reply(router, 409, str(exc))
            handoff_state.persist(router)
        return _reply(router, 200)

    @app.get(
        "/narwhal/engine-builds",
        response_model=EngineBuildsOut,
        summary="Accepted engine builds and the build of each member",
        **controlled,
    )
    async def builds() -> dict[str, Any]:
        return builds_document(router)

    @app.put("/narwhal/engine-builds", summary="Accept the next engine build", **changed)
    async def accept(body: EngineBuildIn) -> Response:
        try:
            contract = read_contract(body.contract, "contract")
        except ValueError as exc:
            return _reply(router, 422, str(exc))
        if problem := engines_problem(body.engines):
            return _reply(router, 422, problem)
        return await change(lambda: accept_build(router, contract, body.engines))

    @app.post(
        "/narwhal/engine-builds/promote",
        summary="Make the next engine build the current one",
        **changed,
    )
    async def promote() -> Response:
        return await change(lambda: promote_build(router))

    @app.delete("/narwhal/engine-builds", summary="Withdraw the next engine build", **changed)
    async def withdraw() -> Response:
        return await change(lambda: withdraw_build(router))

    @app.post(
        "/narwhal/engine-builds/pair",
        response_model=MembershipOut,
        summary="Validate a prefill and a decode engine of the next build and add both",
        dependencies=authenticated["dependencies"],
        responses={
            **authenticated["responses"],
            409: {"model": MembershipOut},
            503: {"model": MembershipOut},
        },
    )
    async def pair(body: EnginePairIn) -> Response:
        if not controls_fleet(router):
            return _pair_reply(router, 503, NOT_CONTROLLING)
        prefill = _pair_entry(body.prefill, "prefill")
        if isinstance(prefill, str):
            return _pair_reply(router, 422, prefill)
        decode = _pair_entry(body.decode, "decode")
        if isinstance(decode, str):
            return _pair_reply(router, 422, decode)
        async with router.lifecycle.lock:
            if not controls_fleet(router):
                return _pair_reply(router, 503, NOT_CONTROLLING)
            outcomes = await join_pair(
                router, (prefill, decode), transport=router.lifecycle_transport
            )
            handoff_state.persist(router)
        if all(outcome.joined for outcome in outcomes):
            return _pair_reply(router, 200, pair=outcomes)
        status = 503 if not controls_fleet(router) else 409
        error = "; ".join(dict.fromkeys(outcome.error for outcome in outcomes if outcome.error))
        return _pair_reply(router, status, error, outcomes)
