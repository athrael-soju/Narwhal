"""Attestation and process identity checks of the engines."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import httpx

from ...config import EngineSpec, FleetConfig
from ...engines.attestation import (
    AttestedIdentity,
    IdentityRead,
    attest_identity,
    fetch_spec_identity,
    new_nonce,
    process_start_over,
    read_attestation,
    read_process_start_of,
)
from ...engines.trust import endpoint
from ...engines.wire import LocalFailure, local_failure
from ...profiling.generation import (
    AttestationMismatch,
    binding_digest,
    bound_profiles,
    profile_generation_problems,
    read_generation,
)
from .manager import LifecycleManager

if TYPE_CHECKING:
    from ...serving.router.routing import NarwhalRouter

log = logging.getLogger("narwhal.lifecycle")


async def attest_member(
    router: NarwhalRouter,
    spec: EngineSpec,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    payload: Any = None,
    nonce: str | None = None,
    identify: IdentityRead | None = None,
) -> AttestedIdentity:
    """Attested identity of an engine, with its trust revoked when attestation fails.

    A given payload comes with the nonce it was read with; without one, the router reads the
    attestation over a new nonce.
    """
    transport = router.lifecycle_transport if transport is None else transport
    router.attested_specs[endpoint(spec.url)] = spec
    if payload is None:
        nonce = new_nonce()
        payload = await read_attestation(
            spec, timeout_s=router.cfg.health_timeout_s, transport=transport, nonce=nonce
        )
    if nonce is None:
        raise ValueError(f"{spec.iid}: the router verifies only an attestation read over a nonce")
    attested = await attest_identity(
        router.cfg,
        spec,
        payload,
        transport=transport,
        trusted_start=router.trust.start(spec.url),
        identify=fetch_spec_identity if identify is None else identify,
        nonce=nonce,
    )
    start = attested.identity.process_start_time_seconds
    if attested.failures or not router.trust.observe(spec.url, start):
        router.trust.revoke(spec.url)
    return attested


async def live_process_start(router: NarwhalRouter, url: str) -> float:
    """Process start time read from the sidecar of an attested engine."""
    spec = router.attested_specs.get(endpoint(url))
    if spec is None:
        raise ValueError(f"{url} is no engine the router attested")
    if router.process_client is None:
        router.process_client = httpx.AsyncClient(
            timeout=router.cfg.health_timeout_s,
            transport=router.lifecycle_transport,
            limits=httpx.Limits(max_keepalive_connections=0),
        )
    return await process_start_over(router.process_client, router.cfg, spec)


def exclude_refused(router: NarwhalRouter, url: str) -> None:
    """Hold the engine at a URL out of placement after it refused a connection."""
    for spec in router.membership:
        if (
            endpoint(spec.url) != endpoint(url)
            or spec.iid in router.scheduler.draining
            or spec.iid in router.scheduler.ejected
        ):
            continue
        if router.scheduler.availability.hold_unattested(spec.iid):
            reason = "connection refused; the engine must attest again"
            log.warning("held %s out of placement: %s", spec.iid, reason)
            router.lifecycle._emit(
                "process_excluded",
                iid=spec.iid,
                reason=reason,
                previous_process_start=router.lifecycle.process_starts.get(spec.iid),
                observed_process_start=None,
            )


async def check_process_identities(
    router: NarwhalRouter, engines: list[str] | None = None
) -> list[str]:
    """Attest the engines in service and eject those whose process changed or cannot be verified."""
    from ..standby import controls_fleet

    cfg: FleetConfig = router.cfg
    manager: LifecycleManager = router.lifecycle
    contract = cfg.engine_contract
    if contract is None:
        return []
    async with manager.lock:
        if not controls_fleet(router):
            return []
        if cfg.engine_restart_policy == "whole_wave" and router.scheduler.ejected:
            manager.require_restart_wave("an engine was excluded")
        if manager.wave_id:
            manager.identities_ready = True
            return []
        selected = set(engines) if engines is not None else set(router.membership.ids)
        specs = [
            spec
            for spec in router.membership
            if spec.iid in selected
            and spec.iid not in router.scheduler.ejected
            and spec.iid not in router.scheduler.draining
        ]

        def deferred(spec: EngineSpec, cause: object, *, hold: bool) -> tuple[None, str]:
            # The router ran out of its own resources, which says nothing about the engine:
            # check it again on the next pass, and keep it out of placement meanwhile when it
            # holds no trust yet or its role is unknown.
            log.info(
                "%s: identity check deferred; the router ran out of its own resources: %s",
                spec.iid,
                cause,
            )
            if hold or not router.trust.allows(spec.url):
                router.scheduler.availability.hold_unattested(spec.iid)
            return None, ""

        async def inspect(spec: EngineSpec) -> tuple[float | None, str]:
            try:
                attested = await attest_member(router, spec)
                if attested.failures:
                    return None, "attestation: " + "; ".join(attested.failures)
                payload = attested.payload
                problems = profile_generation_problems(
                    router.profiles, spec.iid, binding_digest(payload), contract=True
                )
                if problems:
                    return None, "; ".join(problems)
                start = attested.identity.process_start_time_seconds
                router.trust.grant(spec.url, start)
                router.attested(spec.iid, payload)
                if manager.process_starts.get(spec.iid) != start:
                    switched = await router.resume_role(spec.iid)
                    if isinstance(switched, LocalFailure):
                        return deferred(spec, switched, hold=True)
                    if switched is not None:
                        return None, f"role switch failed: {switched}"
                return start, ""
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
                if local_failure(exc):
                    return deferred(spec, exc, hold=False)
                if isinstance(exc, OSError):
                    raise
                router.trust.revoke(spec.url)
                return None, f"process identity unavailable: {type(exc).__name__}"

        results = await asyncio.gather(*(inspect(spec) for spec in specs))
        if not controls_fleet(router):
            return []
        excluded: list[str] = []
        for spec, (start, error) in zip(specs, results, strict=True):
            previous = manager.process_starts.get(spec.iid)
            changed = start is not None and previous is not None and start != previous
            if error or changed:
                router.trust.revoke(spec.url)
                router.scheduler.eject(spec.iid, "process_identity")
                excluded.append(spec.iid)
                manager._emit(
                    "process_excluded",
                    iid=spec.iid,
                    reason=error or "engine process changed",
                    previous_process_start=previous,
                    observed_process_start=start,
                )
            elif start is not None and spec.iid in router.membership:
                manager.process_starts[spec.iid] = start
                router.scheduler.availability.attested_again(spec.iid)
        if excluded and cfg.engine_restart_policy == "whole_wave":
            manager.require_restart_wave("engine identity changed or could not be verified")
        manager.identities_ready = True
        return excluded


async def capture_process_identities(
    cfg: FleetConfig,
    engines: list[str],
    *,
    specs: dict[str, EngineSpec],
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[dict[str, float], dict[str, str]]:
    """Process start times of engines before a drain, with the failure of each unreadable one."""
    starts: dict[str, float] = {}
    failures: dict[str, str] = {}
    if cfg.engine_contract is None or cfg.contract_missing():
        detail = "lifecycle drain requires a complete engine_contract"
        return {}, dict.fromkeys(engines, detail)
    for iid in engines:
        try:
            start = await read_process_start_of(
                cfg, specs[iid], transport=transport, identify=fetch_spec_identity
            )
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
            if local_failure(exc):
                failures[iid] = (
                    f"process identity could not be read because the router ran out of its own "
                    f"resources ({type(exc).__name__}); repeat the request"
                )
            elif isinstance(exc, OSError):
                raise
            else:
                failures[iid] = f"process identity unreadable: {type(exc).__name__}"
        else:
            starts[iid] = start
    return starts, failures


async def allow_profile_recovery(router: NarwhalRouter, iid: str) -> bool:
    """Check that a recovering engine still matches its profiles, and eject it when it does not."""
    from ..standby import controls_fleet

    manager = router.lifecycle
    async with manager.lock:
        if (
            not controls_fleet(router)
            or router.lifecycle_blocked
            or iid in router.scheduler.draining
            or iid not in router.membership
        ):
            return False
        if router.cfg.engine_restart_policy == "whole_wave" and iid in router.scheduler.ejected:
            manager.require_restart_wave("engine recovery requires a managed whole-wave restart")
            return False
        spec = router.membership.spec(iid)
        try:
            live = ""
            if bound_profiles(router.profiles, iid) and router.cfg.engine_contract is not None:
                attested = await attest_member(router, spec)
                if attested.failures:
                    raise AttestationMismatch("; ".join(attested.failures))
                router.trust.grant(spec.url, attested.identity.process_start_time_seconds)
                live = binding_digest(attested.payload)
            elif bound_profiles(router.profiles, iid):
                generation = await read_generation(
                    router.cfg, spec, transport=router.lifecycle_transport
                )
                live = generation.digest
            problems = profile_generation_problems(
                router.profiles, iid, live, contract=router.cfg.engine_contract is not None
            )
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
            if local_failure(exc):
                log.info(
                    "%s: profile check deferred; the router ran out of its own resources: %s",
                    iid,
                    exc,
                )
                return False
            if isinstance(exc, OSError):
                raise
            problems = [
                f"{iid} profile generation unreadable: {type(exc).__name__}; "
                "restart its attestation sidecar if it answers HTTP 503"
            ]
        if (
            not controls_fleet(router)
            or router.lifecycle_blocked
            or iid in router.scheduler.draining
            or iid not in router.membership
        ):
            return False
        if not problems:
            return True
        router.scheduler.eject(iid, "profile_generation")
        manager._emit("profile_recovery_blocked", iid=iid, error="; ".join(problems))
        if router.cfg.engine_restart_policy == "whole_wave":
            manager.require_restart_wave("profile generation could not be verified")
        return False
