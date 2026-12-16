"""FastAPI application of the router: lifespan, inspection routes and completion routes."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Header
from fastapi import Request as HTTPRequest
from fastapi.responses import JSONResponse, Response
from prometheus_client.core import Metric

from .. import __version__
from ..config import FleetConfig
from ..engines.attestation import fleet_attestation_key
from ..observability import restarts
from ..observability.journal import RunJournal
from ..observability.metrics.deployment import read_status, render_deployment
from ..observability.metrics.families import add_metrics_route
from ..observability.metrics.render import render
from ..observability.targets import scrape_targets
from ..runtime import state as handoff_state
from ..runtime.control import Standby, router_lease, take_control
from ..runtime.control_token import UNAUTHENTICATED_ERROR, authorized, read_token, token_problem
from ..runtime.lease import LeaseOptions, RouterLease
from ..runtime.lifecycle.identity import check_process_identities
from ..runtime.monitoring import monitor_loop, residency_loop
from ..runtime.standby import (
    await_identities,
    control_ready,
    controls_fleet,
    lease_role,
    open_if_due,
    ready,
)
from ..runtime.transfer_refresh import refresh_idle_consumers
from .builds_api import add_build_routes
from .completion import completion_body_error
from .engines_api import add_engine_routes
from .ingress import (
    LIFECYCLE,
    BodyTooLarge,
    ServingIngress,
    bounded_body,
    parsed_json,
    serve_connected,
)
from .lifecycle import RequestLifecycle
from .lifecycle_api import add_lifecycle_routes
from .outcomes import error_response
from .records import (
    CONTROLLED_READ,
    FleetNotControlled,
    monitoring_degraded_reason,
    not_controlling_response,
    not_ready_response,
    require_control,
    require_control_or_diagnostic,
)
from .router.routing import NarwhalRouter
from .saturation import measure_loop_lag
from .schemas import HealthOut, ModelsOut, StateOut
from .startup import check_startup

log = logging.getLogger("narwhal.app")


_FORWARD_HEADERS = ("x-request-id",)
UNAUTHENTICATED: dict[int | str, dict[str, Any]] = {
    401: {"description": "The request carries no control token, or another one"}
}


class Unauthenticated(Exception):
    """Request without the router control token."""

    pass


async def _unauthenticated(request: HTTPRequest, exc: Exception) -> Response:
    return JSONResponse(
        UNAUTHENTICATED_ERROR, status_code=401, headers={"WWW-Authenticate": "Bearer"}
    )


def create_app(
    cfg: FleetConfig | None = None,
    max_concurrent: int | None = None,
    journal_path: Path | str | None = None,
    standby_of: str | None = None,
    standby_probe_interval_s: float | None = None,
    standby_takeover_after: int | None = None,
    standby_max_handoff_age_s: float | None = None,
    standby_transport: httpx.AsyncBaseTransport | None = None,
    lease_path: Path | str | None = None,
    lease_witness: Path | str | None = None,
    kubernetes_lease: str | None = None,
    lease_url: str | None = None,
    router_id: str = "router",
    lease_ttl_s: float = 5.0,
    lease_renew_interval_s: float = 1.0,
    lease_safety_margin_s: float = 1.0,
    lease: RouterLease | None = None,
    lifecycle_transport: httpx.AsyncBaseTransport | None = None,
    deployment_status: Path | str | None = None,
    claim_first: bool = False,
    control_token: str | None = None,
) -> FastAPI:
    """Router application for a fleet, with its lease and standby settings."""
    if control_token is None:
        control_token = read_token()
    elif problem := token_problem(control_token, "control_token"):
        raise ValueError(problem)
    cfg = cfg or FleetConfig.from_env()
    if cfg.engine_api_key_env and hmac.compare_digest(
        control_token.encode(), (os.environ.get(cfg.engine_api_key_env) or "").encode()
    ):
        raise ValueError(
            f"the control token equals the engine API key in {cfg.engine_api_key_env}; "
            "generate a separate token"
        )
    if cfg.engine_contract is not None:
        fleet_attestation_key(cfg.attestation_key_path)
    standby = Standby(
        peer=standby_of,
        probe_interval_s=standby_probe_interval_s,
        takeover_after=standby_takeover_after,
        max_handoff_age_s=standby_max_handoff_age_s,
        transport=standby_transport,
        claim_first=claim_first,
    )
    options = LeaseOptions(
        path=None if lease_path is None else str(lease_path),
        witness=None if lease_witness is None else str(lease_witness),
        kubernetes=kubernetes_lease,
        url=lease_url,
        ttl_s=lease_ttl_s,
        renew_interval_s=lease_renew_interval_s,
        safety_margin_s=lease_safety_margin_s,
    )
    lease = router_lease(lease, options, standby, router_id, control_token)
    journal = RunJournal(
        path=Path(journal_path) if journal_path else cfg.profiles_path.parent / "journal.jsonl",
        max_bytes=cfg.serving.max_journal_bytes,
    )
    router = NarwhalRouter(cfg, journal, max_concurrent=max_concurrent)
    router.lifecycle_transport = lifecycle_transport
    router.standby_peer = standby_of
    router.lease = lease
    router.lease_epoch = 0
    router.lease_holder = ""
    router.failover_blocked = ""

    def stop_server() -> None:
        stop = getattr(app.state, "stop_server", None)
        if stop is not None:
            stop()

    router.on_lease_lost = stop_server

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await check_startup(router, standby=bool(standby_of))
        control = await take_control(
            router,
            standby,
            renew_interval_s=lease_renew_interval_s,
            token=control_token,
            on_lost=stop_server,
        )
        journal.open()
        if controls_fleet(router):
            await check_process_identities(router)
            await refresh_idle_consumers(router)
            open_if_due(router)
        loop = asyncio.create_task(monitor_loop(router))
        lag = asyncio.create_task(measure_loop_lag(router))
        follow = asyncio.create_task(residency_loop(router))
        log.info(
            "narwhal up: %d instances, ttft<=%.3gs tpot<=%.3gs, interval %.2gs, "
            "admitting %d at once",
            len(router.membership),
            cfg.slo.ttft_s,
            cfg.slo.tpot_s,
            cfg.monitor_interval_s,
            router.max_concurrent,
        )
        log.info("journal %s, run %s", journal.path, journal.run)
        try:
            yield
        finally:
            persist_final_state = controls_fleet(router)
            router.standby = True
            loop.cancel()
            lag.cancel()
            follow.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop
            with contextlib.suppress(asyncio.CancelledError):
                await lag
            with contextlib.suppress(asyncio.CancelledError):
                await follow
            for task in control:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            probes = [*router.verifier.tasks, *router.peer_release.tasks]
            for probe in probes:
                probe.cancel()
            await asyncio.gather(*probes, return_exceptions=True)
            await router.engines.aclose()
            await router.residency_client.aclose()
            if router.process_client is not None:
                await router.process_client.aclose()
            if persist_final_state and (lease is None or lease.valid()):
                with contextlib.suppress(OSError):
                    handoff_state.save(router, handoff_state.snapshot(router))
            if lease is not None:
                await asyncio.to_thread(lease.release)
            journal.close()

    async def yield_control() -> None:
        if lease is None or not controls_fleet(router):
            return
        router.standby = True
        router.failover_blocked = "shutting down"
        with contextlib.suppress(OSError):
            handoff_state.save(router, handoff_state.snapshot(router))
        await asyncio.to_thread(lease.release)
        log.info("released the lease at epoch %d for shutdown", router.lease_epoch)

    def begin_shutdown() -> None:
        router.stopping = True

    # FastAPI's telemetry is off for the reason in engines/attestation_server.py.
    app = FastAPI(
        title="narwhal",
        version=__version__,
        lifespan=lifespan,
        telemetry={"tracing": False, "metrics": False, "logs": False},
    )
    app.state.router = router
    app.state.yield_control = yield_control
    app.state.begin_shutdown = begin_shutdown
    app.add_middleware(ServingIngress, router=router, control_token=control_token)
    app.add_exception_handler(FleetNotControlled, not_controlling_response)
    app.add_exception_handler(Unauthenticated, _unauthenticated)

    async def require_token(request: HTTPRequest) -> None:
        if not authorized(request.headers.get("authorization"), control_token):
            raise Unauthenticated

    authenticated: dict[str, Any] = {
        "dependencies": [Depends(require_token)],
        "responses": UNAUTHENTICATED,
    }
    controlled: dict[str, Any] = {
        "dependencies": [Depends(require_token), Depends(require_control)],
        "responses": UNAUTHENTICATED | CONTROLLED_READ,
    }
    diagnosable: dict[str, Any] = {
        "dependencies": [Depends(require_token), Depends(require_control_or_diagnostic)],
        "responses": UNAUTHENTICATED | CONTROLLED_READ,
    }

    @app.get("/v1/models", response_model=ModelsOut, summary="Model served by the router")
    async def models() -> dict[str, Any]:
        return {
            "object": "list",
            "data": [{"id": cfg.model, "object": "model", "owned_by": "narwhal"}],
        }

    @app.get(
        "/health",
        response_model=HealthOut,
        summary="Router state and engine counts",
        responses={503: {"description": "The router lost its lease and is about to exit"}},
    )
    async def health(response: Response) -> dict[str, Any]:
        if router.lease_lost:
            response.status_code = 503
        status = (
            "ok"
            if ready(router)
            else (
                "fenced"
                if lease_role(router) == "fenced"
                else (
                    "maintenance"
                    if router.lifecycle_blocked
                    else ("standby" if router.standby else "degraded")
                )
            )
        )
        return {
            "status": status,
            "instances": len(router.membership),
            "available_instances": len(router.scheduler.live_instances()),
        }

    @app.get("/ready", summary="Whether the router accepts inference traffic")
    async def readiness() -> Response:
        serving = ready(router) and not router.stopping
        content = {
            "status": "ready" if serving else "not_ready",
            "control_ready": control_ready(router) and not router.stopping,
            "controls_fleet": controls_fleet(router) and not router.stopping,
            "epoch": router.lease_epoch,
            "holder": router.lease_holder,
            "reason": router.failover_blocked
            or ("shutting down" if router.stopping else "")
            or router.lifecycle_blocked
            or monitoring_degraded_reason(router)
            or ("shadowing" if router.standby else "")
            or ("lease expired" if not controls_fleet(router) else "")
            or (
                "engine identity validation pending"
                if not router.lifecycle.identities_ready
                else ""
            )
            or ("no available engines" if not router.scheduler.live_instances() else ""),
        }
        if serving:
            return JSONResponse(content=content)
        return JSONResponse(status_code=503, content=content, headers={"retry-after": "1"})

    @app.get("/narwhal/handoff", summary="The live control-plane handoff document", **controlled)
    async def handoff(
        x_narwhal_handoff_nonce: str | None = Header(
            None,
            pattern=f"^{handoff_state.NONCE.pattern}$",
            description="Nonce of the standby's request, 32 lowercase hexadecimal digits. The "
            "router responds with a version 3 handoff signed over it, or with version 2 when the "
            "request has none",
        ),
    ) -> JSONResponse:
        response = JSONResponse(
            content=handoff_state.answer(router, x_narwhal_handoff_nonce),
            headers={"cache-control": "no-store"},
        )
        body = bytes(response.body)
        signature = handoff_state.sign(json.loads(body), body, control_token)
        response.headers[handoff_state.SIGNATURE_HEADER] = signature
        return response

    status_path = Path(deployment_status) if deployment_status is not None else None
    restart_count = restarts.supervisor("router")

    async def metrics() -> list[Metric]:
        found = list(
            render(
                router.state(),
                router.histograms,
                router.monitor.requests_sent,
                adopted=router.adopted,
            )
        )
        if status_path is not None:
            found += render_deployment(read_status(status_path))
        if restart_count is not None:
            found += restarts.render_restarts(await asyncio.to_thread(restart_count))
        return found

    add_metrics_route(app, metrics)

    @app.get(
        "/narwhal/targets",
        summary="Engine scrape targets for Prometheus HTTP discovery",
        **controlled,
    )
    async def targets() -> list[dict[str, Any]]:
        return scrape_targets(cfg, router.membership)

    @app.get(
        "/narwhal/state",
        response_model=StateOut,
        summary="Current router and scheduler state",
        **diagnosable,
    )
    async def state() -> dict[str, Any]:
        return router.state()

    add_engine_routes(app, router, controlled, authenticated)

    add_build_routes(app, router, controlled, authenticated)

    add_lifecycle_routes(app, router, authenticated, diagnosable)

    @app.post("/v1/completions", summary="Serve a text completion request")
    async def completions(request: HTTPRequest) -> Response:
        if not ready(router):
            await await_identities(router)
        if not ready(router):
            return not_ready_response(router, request.scope.get(LIFECYCLE))
        body = await _completion_body(router, request)
        if not isinstance(body, dict):
            return body
        return await serve_connected(router, request, body, _headers(request))

    @app.post("/v1/chat/completions", summary="Serve a chat completion request")
    async def chat_completions(request: HTTPRequest) -> Response:
        if not ready(router):
            await await_identities(router)
        if not ready(router):
            return not_ready_response(router, request.scope.get(LIFECYCLE))
        body = await _completion_body(router, request)
        if not isinstance(body, dict):
            return body
        return await serve_connected(router, request, body, _headers(request))

    return app


async def _completion_body(
    router: NarwhalRouter, request: HTTPRequest
) -> dict[str, Any] | JSONResponse:
    """Parsed completion body, or the error response for an oversized or invalid body."""
    state: RequestLifecycle | None = request.scope.get(LIFECYCLE)
    try:
        raw = parsed_json(await bounded_body(request, router.cfg.serving.max_request_bytes))
    except BodyTooLarge:
        if state is not None:
            state.finish(
                "invalid",
                error="request body exceeds max_request_bytes",
                status=413,
                error_type="request_too_large",
            )
        return error_response(413, "request_too_large", "request body exceeds max_request_bytes")
    except (ValueError, RecursionError):
        message = "the request body is not valid JSON or has a value that the router cannot encode"
        return _invalid_refusal(state, message, None)
    dialect = router.engines.dialect
    problem = completion_body_error(
        raw,
        dialect.reserved_fields,
        router.cfg.serving.media_domains,
        dialect.media_types,
        dialect.name,
    )
    if problem is not None:
        return _invalid_refusal(state, *problem)
    problem = dialect.refused_request(request.url.path, raw)
    if problem is not None:
        return _invalid_refusal(state, *problem)
    for name in dialect.stream_refused_fields(request.url.path):
        if raw.get(name):
            return _invalid_refusal(
                state, f"{name} is not supported on {request.url.path} by {dialect.name}", name
            )
    match raw.get("prompt"):
        case [str() | list() as prompt]:
            raw["prompt"] = prompt
    return raw


def _invalid_refusal(
    state: RequestLifecycle | None, message: str, param: str | None
) -> JSONResponse:
    if state is not None:
        state.finish("invalid", error=message, status=400, error_type="invalid_request_error")
    return error_response(400, "invalid_request_error", message, param=param, code=None)


def _headers(request: HTTPRequest) -> dict[str, str]:
    return {k: v for k, v in request.headers.items() if k.lower() in _FORWARD_HEADERS}
