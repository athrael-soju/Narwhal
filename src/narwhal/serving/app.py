from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import math
import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI
from fastapi import Request as HTTPRequest
from fastapi.responses import JSONResponse, Response

from .. import __version__
from ..config import FleetConfig
from ..observability import restarts
from ..observability.journal import RunJournal
from ..observability.metrics.deployment import read_status, render_deployment
from ..observability.metrics.exposition import CONTENT_TYPE
from ..observability.metrics.render import render
from ..observability.targets import scrape_targets
from ..profiling.calibration import verify_calibration
from ..profiling.membership import engine_set_problem, generation_problems
from ..runtime import state as handoff_state
from ..runtime.lease import FileLease, LeaseError, RouterLease
from ..runtime.lifecycle.identity import capture_process_identities, check_process_identities
from ..runtime.lifecycle.readmission import validate_readmission
from ..runtime.lifecycle.records import LifecycleError, ValidationOutcome
from ..runtime.monitoring import monitor_loop, residency_loop
from ..runtime.standby import (
    MAX_HANDOFF_AGE_S,
    PROBE_INTERVAL_S,
    TAKEOVER_AFTER,
    control_ready,
    controls_fleet,
    lease_renew_loop,
    lease_role,
    ready,
    standby_loop,
)
from ..runtime.transfer_refresh import refresh_idle_consumers
from .completion import completion_body_error
from .control_token import UNAUTHENTICATED_ERROR, authorized, read_token, token_problem
from .engines_api import add_engine_routes
from .ingress import LIFECYCLE, BodyTooLarge, ServingIngress, bounded_body, serve_connected
from .lifecycle import RequestLifecycle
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
from .schemas import DrainIn, HealthOut, ModelsOut, ReadmitIn, StateOut

log = logging.getLogger("narwhal.app")


_FORWARD_HEADERS = ("x-request-id",)
UNAUTHENTICATED: dict[int | str, dict[str, Any]] = {
    401: {"description": "The request carries no control token, or another one"}
}


class Unauthenticated(Exception):
    """A control route's request carries no valid control token."""


async def _unauthenticated(request: HTTPRequest, exc: Exception) -> Response:
    # The answer names the token's setting and says nothing of the route or the token.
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
    """Build the router application.

    With `standby_of`, the router shadows that peer and takes over its lease. `claim_first` makes it
    claim the lease at start instead. The lease is a file at `lease_path`, the Kubernetes Lease
    named `kubernetes_lease`, or the lease `narwhal-witness` holds at `lease_url`. `control_token`,
    by default `NARWHAL_ROUTER_TOKEN`, is the bearer token that membership, trust and lifecycle
    routes require. The router refuses to start without one.
    """
    if control_token is None:
        control_token = read_token()
    elif problem := token_problem(control_token, "control_token"):
        raise ValueError(problem)
    cfg = cfg or FleetConfig.from_env()
    # The engines hold their key, so a token equal to it would let an engine change the fleet.
    if cfg.engine_api_key_env and hmac.compare_digest(
        control_token.encode(), (os.environ.get(cfg.engine_api_key_env) or "").encode()
    ):
        raise ValueError(
            f"the control token equals the engine API key in {cfg.engine_api_key_env}; "
            "generate a separate token"
        )
    if claim_first and not standby_of:
        raise ValueError("claim_first needs standby_of, the peer to shadow after a lost claim")
    leases = (lease, lease_path, kubernetes_lease, lease_url)
    if sum(option is not None for option in leases) > 1:
        raise ValueError("give one of lease, lease_path, kubernetes_lease and lease_url")
    if lease_witness and lease_path is None:
        raise ValueError("lease_witness needs lease_path")
    if standby_of and all(option is None for option in leases):
        raise ValueError(
            "automatic standby takeover requires a shared lease_path, a kubernetes_lease or a "
            "lease_url"
        )
    for name, value in (
        ("lease_ttl_s", lease_ttl_s),
        ("lease_renew_interval_s", lease_renew_interval_s),
        ("lease_safety_margin_s", lease_safety_margin_s),
        ("standby_probe_interval_s", standby_probe_interval_s),
        ("standby_max_handoff_age_s", standby_max_handoff_age_s),
    ):
        if value is not None and not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
    if lease_safety_margin_s < 0:
        raise ValueError("lease_safety_margin_s must be nonnegative")
    if lease_renew_interval_s <= 0 or lease_ttl_s <= lease_renew_interval_s + lease_safety_margin_s:
        raise ValueError(
            "lease_ttl_s must exceed the renewal interval plus the clock safety margin"
        )
    if standby_max_handoff_age_s is not None and standby_max_handoff_age_s <= 0:
        raise ValueError("standby_max_handoff_age_s must be positive")
    if standby_probe_interval_s is not None and standby_probe_interval_s <= 0:
        raise ValueError("standby_probe_interval_s must be positive")
    if standby_takeover_after is not None and standby_takeover_after < 1:
        raise ValueError("standby_takeover_after must be at least 1")
    holder = f"{router_id}:{uuid.uuid4().hex}"
    if kubernetes_lease is not None:
        from ..runtime.kubernetes_lease import KubernetesLease

        lease = KubernetesLease.in_cluster(
            kubernetes_lease, holder, lease_ttl_s, safety_margin_s=lease_safety_margin_s
        )
    elif lease_url is not None:
        from ..runtime.witness_lease import WitnessLease

        lease = WitnessLease(
            lease_url,
            holder,
            lease_ttl_s,
            control_token,
            safety_margin_s=lease_safety_margin_s,
        )
    elif lease is None and lease_path is not None:
        file_lease = FileLease(
            Path(lease_path),
            holder,
            lease_ttl_s,
            safety_margin_s=lease_safety_margin_s,
            witness=Path(lease_witness) if lease_witness else None,
        )
        lease = file_lease
        try:
            orphans = file_lease.remove_orphans()
        except (OSError, LeaseError) as exc:
            log.warning("could not remove orphaned lease temporary files: %s", exc)
            orphans = []
        for orphan in orphans:
            log.info("removed the orphaned lease temporary file %s", orphan)
    journal = RunJournal(
        path=Path(journal_path) if journal_path else cfg.profiles_path.parent / "journal.jsonl"
    )
    router = NarwhalRouter(cfg, journal, max_concurrent=max_concurrent)
    router.lifecycle_transport = lifecycle_transport
    router.lease = lease
    router.lease_epoch = 0
    router.lease_holder = ""
    router.failover_blocked = ""

    def stop_server() -> None:
        """Ask the server that runs this app, when `narwhal-serve` set one, to shut down."""
        stop = getattr(app.state, "stop_server", None)
        if stop is not None:
            stop()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # A resumed handoff that carries membership sets the engine set the checks cover.
        adopted = False
        if cfg.resume and not standby_of:
            saved = handoff_state.load(cfg.state_path)
            handoff = handoff_state.apply(router, saved)
            adopted = handoff.membership_adopted
            if not handoff.applied:
                log.info("no control-plane handoff applied: %s", handoff.why)
                if cfg.engine_contract is not None and cfg.state_path.exists():
                    router.lifecycle.require_restart_wave(f"handoff rejected: {handoff.why}")
        calibration = await verify_calibration(
            cfg, engines=router.membership.specs, transport=lifecycle_transport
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
        # A resumed engine set keeps the profiles of engines that left it. A standby's store may
        # already hold an engine that joined on the primary; its takeover checks the set it serves.
        exact = not adopted and not standby_of
        if problem := engine_set_problem(
            router.profiles, router.membership.ids, "configured", exact=exact
        ):
            raise RuntimeError(problem)
        # The takeover refuses extra profiles unless it adopts a membership that holds them.
        extra: str | None = None
        if not exact and not adopted:
            extra = engine_set_problem(
                router.profiles, router.membership.ids, "configured", exact=True
            )
            if extra:
                log.warning("standby profile store: %s", extra)
        router.checked_engines = tuple(router.membership.ids)
        router.checked_exact = exact or not extra
        generation_failures = await generation_problems(
            cfg, router.profiles, router.membership.specs, transport=lifecycle_transport
        )
        if generation_failures:
            raise RuntimeError("; ".join(generation_failures))
        watch = None
        lease_watch = None
        claimed = False
        if lease is not None:
            if standby_of and not claim_first:
                router.standby = True
            else:
                try:
                    claimed = lease.claim()
                except LeaseError as exc:
                    if not standby_of:
                        router.failover_blocked = f"lease unavailable: {exc}"
                    log.warning("could not claim the lease at start: %s", exc)
                if claimed:
                    router.lease_epoch = lease.epoch
                    router.lease_holder = lease.holder
                else:
                    router.standby = True
                    if not standby_of:
                        router.failover_blocked = (
                            router.failover_blocked or "lease held by another router"
                        )
                    else:
                        log.warning(
                            "another router claimed the lease first; shadowing %s", standby_of
                        )
            lease_watch = asyncio.create_task(
                lease_renew_loop(router, lease_renew_interval_s, on_lost=stop_server)
            )
            if claimed and (delay := lease.serving_delay()):
                # The lease may have had a holder this router never saw; its renewals go on.
                log.warning(
                    "claimed epoch %d; waiting %.1fs for any unseen holder's lease to lapse",
                    lease.epoch,
                    delay,
                )
                await asyncio.sleep(delay)
        if standby_of and not claimed:
            # A polled handoff is fresher than the local resume file.
            if lease is None:
                raise ValueError("automatic standby takeover requires a shared lease")
            router.standby = True
            watch = asyncio.create_task(
                standby_loop(
                    router,
                    standby_of,
                    lease,
                    probe_interval_s=standby_probe_interval_s or PROBE_INTERVAL_S,
                    takeover_after=standby_takeover_after or TAKEOVER_AFTER,
                    max_handoff_age_s=standby_max_handoff_age_s or MAX_HANDOFF_AGE_S,
                    transport=standby_transport,
                    token=control_token,
                )
            )
        journal.open()
        if controls_fleet(router):
            await check_process_identities(router)
            await refresh_idle_consumers(router)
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
            if watch is not None:
                watch.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watch
            if lease_watch is not None:
                lease_watch.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await lease_watch
            probes = [*router.verifier.tasks, *router.peer_release.tasks]
            for probe in probes:
                probe.cancel()
            await asyncio.gather(*probes, return_exceptions=True)
            await router.engines.aclose()
            await router.residency_client.aclose()
            # Only a router still holding the lease after cleanup writes the final handoff.
            if persist_final_state and (lease is None or lease.valid()):
                with contextlib.suppress(OSError):
                    handoff_state.save(router, handoff_state.snapshot(router))
            if lease is not None:
                await asyncio.to_thread(lease.release)
            journal.close()

    async def yield_control() -> None:
        """Release a held lease as shutdown starts, before in-flight requests drain.

        The standby takes over while this process finishes its open streams. Without a lease,
        the router keeps control until the drain ends and writes its final handoff then.
        """
        if lease is None or not controls_fleet(router):
            return
        router.standby = True
        router.failover_blocked = "shutting down"
        with contextlib.suppress(OSError):
            handoff_state.save(router, handoff_state.snapshot(router))
        # Off the event loop: the drain's open streams keep running while the store answers.
        await asyncio.to_thread(lease.release)
        log.info("released the lease at epoch %d for shutdown", router.lease_epoch)

    def begin_shutdown() -> None:
        """Refuse readiness and fleet-state reads from the start of shutdown, still serving."""
        router.stopping = True

    app = FastAPI(title="narwhal", version=__version__, lifespan=lifespan)
    app.state.router = router
    app.state.yield_control = yield_control
    app.state.begin_shutdown = begin_shutdown
    app.add_middleware(ServingIngress, router=router, control_token=control_token)
    app.add_exception_handler(FleetNotControlled, not_controlling_response)
    app.add_exception_handler(Unauthenticated, _unauthenticated)

    async def require_token(request: HTTPRequest) -> None:
        if not authorized(request.headers.get("authorization"), control_token):
            raise Unauthenticated

    # Routes that change membership, trust or lifecycle need the control token.
    authenticated: dict[str, Any] = {
        "dependencies": [Depends(require_token)],
        "responses": UNAUTHENTICATED,
    }
    # Routes that describe the fleet answer only from the router that holds the lease.
    controlled: dict[str, Any] = {
        "dependencies": [Depends(require_control)],
        "responses": CONTROLLED_READ,
    }
    # Diagnostic bundles keep a standby's state and lifecycle documents as evidence.
    diagnosable: dict[str, Any] = {
        "dependencies": [Depends(require_control_or_diagnostic)],
        "responses": CONTROLLED_READ,
    }

    @app.get("/v1/models", response_model=ModelsOut, summary="The one model this router fronts")
    async def models() -> dict[str, Any]:
        return {
            "object": "list",
            "data": [{"id": cfg.model, "object": "model", "owned_by": "narwhal"}],
        }

    @app.get(
        "/health",
        response_model=HealthOut,
        summary="Liveness, and the configured fleet size",
        responses={503: {"description": "The router lost its lease and is about to exit"}},
    )
    async def health(response: Response) -> dict[str, Any]:
        if router.lease_lost:
            # This process never controls the fleet again, so its pod is not Ready.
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

    @app.get("/ready", summary="Active-router readiness for external load balancers")
    async def readiness() -> Response:
        # A stopping router refuses at once, so the load balancer and the standby stop
        # counting on it while it still serves its open connections.
        serving = ready(router) and not router.stopping
        content = {
            "status": "ready" if serving else "not_ready",
            "control_ready": control_ready(router) and not router.stopping,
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
    async def handoff() -> JSONResponse:
        # A standby accepts only a signed document; the token itself never leaves the router.
        response = JSONResponse(content=handoff_state.snapshot(router))
        body = bytes(response.body)
        signature = handoff_state.sign(json.loads(body), body, control_token)
        response.headers[handoff_state.SIGNATURE_HEADER] = signature
        return response

    status_path = Path(deployment_status) if deployment_status is not None else None
    restart_count = restarts.supervisor("router")

    @app.get("/metrics", summary="Prometheus counters and latency histograms")
    async def metrics() -> Response:
        extra = render_deployment(read_status(status_path)) if status_path is not None else []
        if restart_count is not None:
            extra += restarts.render_restarts(await asyncio.to_thread(restart_count))
        return Response(
            content=render(
                router.state(),
                router.ttft,
                router.tpot,
                router.seat,
                router.queue_wait,
                router.monitor.requests_sent,
                adopted=router.adopted,
            )
            + "".join(line + "\n" for line in extra),
            media_type=CONTENT_TYPE,
        )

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
        summary="The live scheduler picture",
        **diagnosable,
    )
    async def state() -> dict[str, Any]:
        return router.state()

    add_engine_routes(app, router, controlled, authenticated)

    @app.get("/narwhal/lifecycle", summary="Engine drain and readmission state", **diagnosable)
    async def lifecycle() -> dict[str, Any]:
        return router.lifecycle.document()

    @app.post(
        "/narwhal/lifecycle/drain", summary="Remove engines from new placement", **authenticated
    )
    async def drain(action: DrainIn) -> Response:
        if not controls_fleet(router):
            return _lifecycle_error(router, 503, "this router does not control the fleet")
        engines = action.engines or (sorted(router.membership.ids) if action.wave else [])
        async with router.lifecycle.lock:
            # The router can lose control while it waits for the lock.
            if not controls_fleet(router):
                return _lifecycle_error(router, 503, "this router does not control the fleet")
            try:
                router.lifecycle.begin(
                    engines,
                    wave=action.wave,
                    deadline_s=action.deadline_s,
                    restart=action.restart,
                )
            except LifecycleError as exc:
                return _lifecycle_error(router, 409, str(exc))
            capture = [
                iid for iid in engines if router.lifecycle.records[iid].old_process_start is None
            ]
            starts, failures = await capture_process_identities(
                cfg,
                capture,
                specs=router.membership.by_id(),
                transport=lifecycle_transport,
            )
            failures = router.lifecycle.bind_drain_identities(capture, starts, failures)
            _persist_handoff(router)
            if not controls_fleet(router):
                return _lifecycle_error(router, 503, "router control was fenced during drain")
            if failures:
                return _lifecycle_error(
                    router,
                    503,
                    "; ".join(f"{iid}: {detail}" for iid, detail in sorted(failures.items())),
                )
            return JSONResponse(content=router.lifecycle.document())

    @app.post(
        "/narwhal/lifecycle/readmit",
        summary="Validate and return engines to placement",
        **authenticated,
    )
    async def readmit(action: ReadmitIn) -> Response:
        if not controls_fleet(router):
            return _lifecycle_error(router, 503, "this router does not control the fleet")
        engines = action.engines or (sorted(router.membership.ids) if action.wave else [])
        async with router.lifecycle.lock:
            if not controls_fleet(router):
                return _lifecycle_error(router, 503, "this router does not control the fleet")
            if action.wave:
                expected = {
                    iid
                    for iid, record in router.lifecycle.records.items()
                    if record.wave_id == router.lifecycle.wave_id
                }
                if not router.lifecycle.wave_id or set(engines) != expected:
                    return _lifecycle_error(
                        router,
                        409,
                        "whole-wave readmission must name the active wave's complete engine set",
                    )
            elif router.lifecycle.wave_id:
                return _lifecycle_error(
                    router,
                    409,
                    "an active whole wave must be validated and readmitted as one engine set",
                )
            elif len(engines) != 1:
                return _lifecycle_error(router, 409, "readmission must name exactly one engine")
            try:
                router.lifecycle.mark_validating(engines)
            except LifecycleError as exc:
                return _lifecycle_error(router, 409, str(exc))
            _persist_handoff(router)
            try:
                outcome = await validate_readmission(
                    router,
                    engines,
                    wave=action.wave,
                    transport=lifecycle_transport,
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
                _persist_handoff(router)
                return _lifecycle_error(
                    router,
                    503,
                    "router control was fenced during validation",
                )
            if outcome.passed and set(outcome.starts) == set(engines):
                router.lifecycle.readmitted(engines, outcome)
                _persist_handoff(router)
                return JSONResponse(content=router.lifecycle.document())
            router.lifecycle.validation_failed(outcome)
            _persist_handoff(router)
            return _lifecycle_error(router, 409, "readmission validation failed")

    @app.post("/v1/completions", summary="Completions, body passed to the engine unchanged")
    async def completions(request: HTTPRequest) -> Response:
        if not ready(router):
            return not_ready_response(router, request.scope.get(LIFECYCLE))
        body = await _completion_body(router, request)
        if not isinstance(body, dict):
            return body
        return await serve_connected(router, request, body, _headers(request))

    @app.post("/v1/chat/completions", summary="Chat, body passed to the engine unchanged")
    async def chat_completions(request: HTTPRequest) -> Response:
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
    state: RequestLifecycle | None = request.scope.get(LIFECYCLE)
    try:
        raw = json.loads(await bounded_body(request, router.cfg.serving.max_request_bytes))
    except BodyTooLarge:
        if state is not None:
            state.finish(
                "invalid",
                error="request body exceeds max_request_bytes",
                status=413,
                error_type="request_too_large",
            )
        return error_response(413, "request_too_large", "request body exceeds max_request_bytes")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _invalid_refusal(state, "the request body is not valid JSON", None)
    dialect = router.engines.dialect
    problem = completion_body_error(raw, dialect.reserved_fields)
    if problem is not None:
        return _invalid_refusal(state, *problem)
    # Every decode leg streams, so a field the engine refuses on a stream fails the request.
    for name in dialect.stream_refused_fields(request.url.path):
        if raw.get(name):
            return _invalid_refusal(
                state, f"{name} is not supported on {request.url.path} by {dialect.name}", name
            )
    return raw


def _invalid_refusal(
    state: RequestLifecycle | None, message: str, param: str | None
) -> JSONResponse:
    if state is not None:
        state.finish("invalid", error=message, status=400, error_type="invalid_request_error")
    return error_response(400, "invalid_request_error", message, param=param, code=None)


def _lifecycle_error(router: NarwhalRouter, status_code: int, message: str) -> Response:
    return JSONResponse(
        status_code=status_code,
        content=router.lifecycle.document(error=message),
    )


def _persist_handoff(router: NarwhalRouter) -> None:
    handoff_state.persist(router)


def _headers(request: HTTPRequest) -> dict[str, str]:
    return {k: v for k, v in request.headers.items() if k.lower() in _FORWARD_HEADERS}
