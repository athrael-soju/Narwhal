"""HTTP routes that list, add and remove the engines of the fleet."""

from __future__ import annotations

import json
import logging
import math
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, Path, Query, Request
from fastapi.responses import JSONResponse, Response

from ..config.loading import read_engine_spec
from ..config.serialization import engine_row
from ..contracts import MEMBERSHIP, versioned
from ..runtime import state as handoff_state
from ..runtime.lifecycle.join import JoinOutcome, join_engine, join_pair, spec_problem
from ..runtime.lifecycle.leave import begin_leave
from ..runtime.lifecycle.records import LifecycleError
from ..runtime.standby import controls_fleet
from .records import NOT_CONTROLLING
from .schemas import EngineSpecIn, MembershipOut

if TYPE_CHECKING:
    from ..config import EngineSpec
    from .router.routing import NarwhalRouter

log = logging.getLogger("narwhal.app")

ENGINE_SPEC_SCHEMA = {
    key: value
    for key, value in EngineSpecIn.model_json_schema(
        ref_template="#/components/schemas/{model}"
    ).items()
    if key != "$defs"
}


def _join_row(join: JoinOutcome) -> dict[str, Any]:
    return {
        "iid": join.iid,
        "joined": join.joined,
        "checks": list(join.checks),
        "failures": list(join.failures),
    }


def membership_document(
    router: NarwhalRouter,
    *,
    error: str = "",
    join: JoinOutcome | None = None,
    pair: list[JoinOutcome] | None = None,
) -> dict[str, Any]:
    """Versioned membership document, with an error and a join or pair join result when given."""
    membership = router.membership
    return versioned(
        MEMBERSHIP,
        {
            "generation": membership.generation,
            "engines": [engine_row(spec) for spec in membership],
            "leaving": sorted(
                iid for iid, record in router.lifecycle.records.items() if record.leaving
            ),
            "error": error,
            "join": None if join is None else _join_row(join),
            "pair": None if pair is None else [_join_row(row) for row in pair],
        },
    )


def _reply(
    router: NarwhalRouter,
    status_code: int,
    *,
    error: str = "",
    join: JoinOutcome | None = None,
    pair: list[JoinOutcome] | None = None,
) -> Response:
    return JSONResponse(
        status_code=status_code,
        content=membership_document(router, error=error, join=join, pair=pair),
    )


def _candidate(body: object, label: str = "engine") -> EngineSpec | str:
    if not isinstance(body, dict):
        return "the request body must be one engine entry object or a list of two"
    if "${" in json.dumps(body):
        return "engine entries sent over HTTP cannot reference environment variables"
    try:
        spec = read_engine_spec(body, label)
    except ValueError as exc:
        return str(exc)
    return spec_problem(spec) or spec


def _candidates(body: object) -> tuple[EngineSpec, ...] | str:
    if not isinstance(body, list):
        found = _candidate(body)
        return found if isinstance(found, str) else (found,)
    if len(body) != 2:
        return "the request body must be one engine entry object or a list of two"
    specs = []
    for index, entry in enumerate(body):
        found = _candidate(entry, f"engines[{index}]")
        if isinstance(found, str):
            return found
        specs.append(found)
    return tuple(specs)


def add_engine_routes(
    app: FastAPI,
    router: NarwhalRouter,
    controlled: dict[str, Any],
    authenticated: dict[str, Any],
) -> None:
    """Add the /narwhal/engines routes to the application."""

    @app.get(
        "/narwhal/engines",
        response_model=MembershipOut,
        summary="The engine membership snapshot and its generation",
        **controlled,
    )
    async def engines() -> dict[str, Any]:
        return membership_document(router)

    @app.post(
        "/narwhal/engines",
        response_model=MembershipOut,
        summary="Validate an engine and add it to the fleet",
        dependencies=authenticated["dependencies"],
        responses={
            **authenticated["responses"],
            409: {"model": MembershipOut},
            422: {"model": MembershipOut},
            503: {"model": MembershipOut},
        },
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": ENGINE_SPEC_SCHEMA}},
            }
        },
    )
    async def join(request: Request) -> Response:
        if not controls_fleet(router):
            return _reply(router, 503, error=NOT_CONTROLLING)
        try:
            body = await request.json()
        except ValueError:
            return _reply(router, 422, error="the request body must be JSON")
        candidates = _candidates(body)
        if isinstance(candidates, str):
            return _reply(router, 422, error=candidates)
        transport = router.lifecycle_transport
        async with router.lifecycle.lock:
            if not controls_fleet(router):
                return _reply(router, 503, error=NOT_CONTROLLING)
            if len(candidates) == 2:
                pair = await join_pair(router, (candidates[0], candidates[1]), transport=transport)
            else:
                pair = [await join_engine(router, candidates[0], transport=transport)]
            handoff_state.persist(router)
        join, rows = (pair[0], None) if len(pair) == 1 else (None, pair)
        if all(outcome.joined for outcome in pair):
            return _reply(router, 200, join=join, pair=rows)
        status = 503 if not controls_fleet(router) else 409
        error = "; ".join(dict.fromkeys(outcome.error for outcome in pair if outcome.error))
        return _reply(router, status, error=error, join=join, pair=rows)

    @app.delete(
        "/narwhal/engines/{iid}",
        response_model=MembershipOut,
        summary="Drain an engine and remove it from the fleet",
        dependencies=authenticated["dependencies"],
        responses={
            **authenticated["responses"],
            202: {"model": MembershipOut},
            404: {"model": MembershipOut},
            409: {"model": MembershipOut},
            503: {"model": MembershipOut},
        },
    )
    async def leave(
        iid: str = Path(description="ID of the engine to remove"),
        deadline_s: float = Query(
            300.0,
            description="Seconds the drain may take before the engine is past its deadline; "
            "positive",
        ),
    ) -> Response:
        if not controls_fleet(router):
            return _reply(router, 503, error=NOT_CONTROLLING)
        if not math.isfinite(deadline_s) or deadline_s <= 0:
            router.lifecycle.membership_counts.leaves["refused"] += 1
            return _reply(router, 409, error="deadline_s must be positive")
        async with router.lifecycle.lock:
            if not controls_fleet(router):
                return _reply(router, 503, error=NOT_CONTROLLING)
            if iid not in router.membership:
                return _reply(router, 404, error=f"unknown engine: {iid}")
            try:
                record = await begin_leave(
                    router, iid, deadline_s=deadline_s, transport=router.lifecycle_transport
                )
            except LifecycleError as exc:
                return _reply(router, 409, error=str(exc))
            handoff_state.persist(router)
        if not controls_fleet(router):
            return _reply(router, 503, error="router control was fenced during the leave")
        if iid not in router.membership:
            return _reply(router, 200)
        if record.state == "blocked":
            return _reply(router, 503, error=record.error)
        return _reply(router, 202)
