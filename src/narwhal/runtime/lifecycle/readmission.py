from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx

from ...config import EngineSpec, FleetConfig
from ...engines.attestation import (
    EngineIdentity,
    attested_launch,
    fetch_spec_identity,
    model_disagreement,
    model_identity,
)
from ...engines.client import EngineError
from ...engines.stream import sse_token_count
from ...engines.validation import recovery_pairs, validation_pairs
from ...profiling.generation import binding_digest, profile_generation_problems
from ...profiling.store import ProfileStore
from ...types import Instance, Role
from .identity import attest_member
from .records import LifecycleError, ValidationOutcome

if TYPE_CHECKING:
    from ...serving.router.routing import NarwhalRouter


def role_bound_pairs(target: str, role: Role, live: list[Instance]) -> list[tuple[str, str]]:
    """Pair `target` with the first live engine in the other role, as `(prefill, decode)`."""
    peer = next((inst.iid for inst in live if inst.role is not role and inst.iid != target), None)
    if peer is None:
        return []
    return [(target, peer)] if role is Role.PREFILL else [(peer, target)]


def _single_pairs(target: EngineSpec, peers: list[EngineSpec]) -> list[tuple[str, str]]:
    try:
        return recovery_pairs(target, peers)
    except ValueError as exc:
        raise LifecycleError(str(exc)) from exc


class _Changed(ValueError):
    """A participant's process or attestation changed during validation."""


async def validate_readmission(
    router: NarwhalRouter,
    engines: list[str],
    *,
    wave: bool,
    transport: httpx.AsyncBaseTransport | None = None,
    candidate: EngineSpec | None = None,
    profiles: ProfileStore | None = None,
) -> ValidationOutcome:
    """Run the readmission gates for `engines`.

    A `candidate` is an engine outside the snapshot that asks to join: it is validated in its
    spec's role against `profiles`, the reloaded store, and `engines` must name only it.
    """
    outcome = ValidationOutcome()
    store = router.profiles if profiles is None else profiles
    cfg: FleetConfig = router.cfg
    contract = cfg.engine_contract
    if cfg.engine_restart_policy == "whole_wave":
        if not wave or set(engines) != set(router.membership.ids):
            for iid in engines:
                outcome.fail(iid, "engine_restart_policy requires whole-wave readmission")
            return outcome
        if any(
            not router.lifecycle.records[iid].restart_required
            or router.lifecycle.records[iid].old_process_start is None
            for iid in engines
        ):
            for iid in engines:
                outcome.fail(iid, "whole-wave recovery requires recorded pre-restart identities")
            return outcome
    if contract is None or cfg.contract_missing():
        for iid in engines:
            outcome.fail(iid, "readmission requires a complete engine_contract")
        return outcome

    by_id = router.membership.by_id()
    if candidate is not None:
        if wave or engines != [candidate.iid]:
            raise LifecycleError("a joining engine is validated alone")
        by_id[candidate.iid] = candidate
    targets = [by_id[iid] for iid in engines]
    if wave:
        participants = list(router.membership)
        pairs = validation_pairs(participants)
    else:
        live = router.scheduler.live_instances(exclude=set(engines))
        if router.scheduler.availability.roles_bound:
            role = (
                candidate.role
                if candidate is not None
                else router.monitor.instances[targets[0].iid].role
            )
            pairs = role_bound_pairs(targets[0].iid, role, live)
            if not pairs:
                for iid in engines:
                    outcome.fail(iid, "fabric validation requires a peer in the opposite role")
                return outcome
        else:
            try:
                pairs = _single_pairs(targets[0], [by_id[inst.iid] for inst in live])
            except LifecycleError as exc:
                outcome.fail(targets[0].iid, str(exc))
                return outcome
        peer_ids = {iid for pair in pairs for iid in pair} - set(engines)
        participants = targets + [by_id[iid] for iid in sorted(peer_ids)]

    participant_ids = {spec.iid for spec in participants}
    if len(router.membership) == 1 and candidate is None:
        outcome.ok(engines[0], "fabric not applicable: single-engine fleet")
    elif len(participant_ids) < 2 or not pairs:
        for iid in engines:
            outcome.fail(iid, "fabric validation requires an eligible peer")
        return outcome

    timeout = cfg.health_timeout_s
    identities: dict[str, EngineIdentity] = {}
    loaded: dict[str, dict[str, Any]] = {}
    # An engine being readmitted runs a new process, or may: it holds the engine credential
    # again only once its attestation verifies below.
    for spec in targets:
        router.trust.revoke(spec.url)
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        for spec in participants:
            if not await router.engines.healthy(spec.url):
                outcome.fail(spec.iid, "health did not answer 200")
                continue
            outcome.ok(spec.iid, "health")
            if not spec.attestation_url:
                router.trust.revoke(spec.url)
                outcome.fail(spec.iid, "attestation_url is not configured")
                continue
            try:
                response = await client.get(spec.attestation_url)
                response.raise_for_status()
                payload = response.json()
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                router.trust.revoke(spec.url)
                outcome.fail(spec.iid, f"attestation unreadable: {type(exc).__name__}")
                continue
            try:
                attested = await attest_member(
                    router,
                    spec,
                    transport=transport,
                    payload=payload,
                    identify=fetch_spec_identity,
                )
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                router.trust.revoke(spec.url)
                outcome.fail(spec.iid, f"process identity unreadable: {type(exc).__name__}")
                continue
            identity = attested.identity
            identities[spec.iid] = identity
            previous = router.lifecycle.process_starts.get(spec.iid)
            if (
                spec.iid not in engines
                and previous is not None
                and (identity.process_start_time_seconds != previous)
            ):
                router.trust.revoke(spec.url)
                router.scheduler.eject(spec.iid, "process_identity")
                outcome.fail(spec.iid, "peer process changed before readmission")
            if attested.failures:
                # No request with the credential goes to an engine whose attestation failed.
                outcome.fail(spec.iid, "attestation: " + "; ".join(attested.failures))
                continue
            if spec.iid in engines or spec.iid not in router.scheduler.ejected:
                router.trust.grant(spec.url, identity.process_start_time_seconds)
            outcome.ok(spec.iid, f"attestation {contract.fingerprint()}")
            if spec.iid in engines:
                loaded[spec.iid] = model_identity(attested_launch(payload))
            router.attested(spec.iid, payload, candidate=spec is candidate)
            # A replacement process starts in its launch role; the fabric check runs in the
            # router's role for it. A joining engine runs in its spec's role.
            if spec is candidate:
                switched = await router.switch_spec_role(spec, spec.role)
            elif spec.iid in engines:
                switched = await router.resume_role(spec.iid)
            else:
                switched = None
            if switched:
                outcome.fail(spec.iid, f"role switch failed: {switched}")
            problems = profile_generation_problems(
                store, spec.iid, binding_digest(payload), contract=True
            )
            for problem in problems:
                outcome.fail(spec.iid, problem)
            if not problems:
                outcome.ok(spec.iid, "profile generation")
            if not router.trust.allows(spec.url):
                outcome.fail(spec.iid, "engine is not attested for its current process")
                continue
            try:
                headers = router.engines._auth(None, spec.url)
                models = await client.get(
                    f"{spec.url}/v1/models",
                    headers=headers,
                    extensions=router.engines.guard(spec.url, headers),
                )
                models.raise_for_status()
                names = [entry["id"] for entry in models.json().get("data", [])]
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                outcome.fail(spec.iid, f"model list unreadable: {type(exc).__name__}")
            else:
                if cfg.model not in names:
                    outcome.fail(spec.iid, f"serves {names}, expected {cfg.model}")
                else:
                    outcome.ok(spec.iid, "model")

        # Each named engine must attest the model identity of every member that is not ejected
        # or draining, or, when every member is named, the one the other named engines attest.
        scheduler = router.scheduler
        references = {
            iid: model_identity(router.launches[iid])
            for iid in router.membership.ids
            if iid not in engines
            and iid in router.launches
            and iid not in scheduler.ejected
            and iid not in scheduler.draining
        }
        # A single-engine fleet has no other engine to compare with.
        if references or len(loaded) > 1:
            for iid, model in loaded.items():
                compared = {**references, iid: model} if references else loaded
                if disagreement := model_disagreement(compared):
                    outcome.fail(iid, f"model identity: {disagreement}")
                else:
                    outcome.ok(iid, "model identity")

        for spec in targets:
            target_identity = identities.get(spec.iid)
            record = router.lifecycle.records.get(spec.iid)
            restart_required = record is not None and record.restart_required
            if target_identity is None:
                continue
            if restart_required and target_identity.process_start_time_seconds <= float(
                (record.old_process_start if record is not None else None) or 0.0
            ):
                outcome.fail(spec.iid, "engine process did not restart after drain")
                continue
            outcome.starts[spec.iid] = target_identity.process_start_time_seconds
            outcome.ok(
                spec.iid,
                "new process identity" if restart_required else "process identity",
            )
            if router.engines.kv.concurrent or not router.trust.allows(spec.url):
                # An engine with concurrent legs serves only paired legs; the fabric pairs generate.
                continue
            router.monitor.sent(spec.iid)
            try:
                headers = router.engines._auth(None, spec.url)
                response = await client.post(
                    f"{spec.url}/v1/completions",
                    headers=headers,
                    extensions=router.engines.guard(spec.url, headers),
                    json={
                        "model": cfg.model,
                        "prompt": "narwhal lifecycle generation check",
                        "max_tokens": 1,
                        "temperature": 0.0,
                        "stream": False,
                    },
                    timeout=cfg.prefill_timeout_s,
                )
                response.raise_for_status()
                choices = response.json().get("choices")
                if not isinstance(choices, list) or not choices:
                    raise ValueError("completion has no choices")
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                outcome.fail(spec.iid, f"generation failed: {type(exc).__name__}")
            else:
                outcome.ok(spec.iid, "generation")

    if outcome.failures:
        return outcome

    async def identities_unchanged() -> bool:
        identity_failed = False
        for spec in participants:
            try:
                async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
                    response = await client.get(spec.attestation_url)
                    response.raise_for_status()
                payload = response.json()
                attested = await attest_member(
                    router,
                    spec,
                    transport=transport,
                    payload=payload,
                    identify=fetch_spec_identity,
                )
                if attested.identity != identities[spec.iid]:
                    router.trust.revoke(spec.url)
                    raise _Changed("process changed during validation")
                if attested.failures:
                    raise _Changed("attestation changed during validation")
                problems = profile_generation_problems(
                    store, spec.iid, binding_digest(payload), contract=True
                )
                for problem in problems:
                    outcome.fail(spec.iid, problem)
                if problems:
                    router.scheduler.eject(spec.iid, "profile_generation")
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                identity_failed = True
                outcome.fail(
                    spec.iid,
                    f"identity changed or unavailable during validation: {type(exc).__name__}",
                )
                # During a join a peer that only failed to answer stays in service.
                if candidate is None or spec is candidate or isinstance(exc, _Changed):
                    router.scheduler.eject(spec.iid, "process_identity")
        if identity_failed and cfg.engine_restart_policy == "whole_wave":
            router.lifecycle.require_restart_wave(
                "process identity changed during validation", reset=True
            )
        return not outcome.failures

    body = {
        "model": cfg.model,
        "prompt": "narwhal lifecycle fabric check",
        "max_tokens": 2,
        "temperature": 0.0,
        **router.engines.dialect.decode_probe_extras(2),
    }
    if router.scheduler.availability.roles_bound:
        # Each engine serves only its live role, so a pair runs from prefill to decode.
        roles = {iid: inst.role for iid, inst in router.monitor.instances.items()}
        if candidate is not None:
            roles[candidate.iid] = candidate.role
        pairs = [
            (source, target)
            for source, target in pairs
            if roles.get(source) is Role.PREFILL and roles.get(target) is Role.DECODE
        ]
        if not pairs:
            for iid in engines:
                outcome.fail(iid, "fabric validation requires a peer in the opposite role")
            return outcome
    for source, target in pairs:
        if not await identities_unchanged():
            return outcome
        try:
            router.monitor.sent(source, target)
            handoff = await router.engines.start_handoff(
                by_id[source].url,
                "/v1/completions",
                body,
                {},
                producer=router.launches.get(source),
            )
            if not await identities_unchanged():
                await handoff.settle(cancel=True)
                handoff.close()
                return outcome
            tokens = 0
            async for batch in router.engines.decode_handoff(
                handoff,
                by_id[target].url,
                "/v1/completions",
                body,
                {},
                first_token_timeout_s=cfg.first_token_timeout_s,
            ):
                tokens += sum(sse_token_count(event) for event in batch)
            if tokens < 1:
                raise EngineError("decode", by_id[target].url, 502, "no tokens")
        except Exception as exc:
            detail = f"fabric {source}->{target}: {type(exc).__name__}: {exc}"
            outcome.fail_fabric(source, detail)
            outcome.fail_fabric(target, detail)
        else:
            outcome.ok(source, f"fabric produce to {target}")
            outcome.ok(target, f"fabric consume from {source}")

    if outcome.failures:
        return outcome
    for spec in targets:
        if not await router.engines.healthy(spec.url):
            outcome.fail(spec.iid, "final health failed after fabric validation")
        else:
            outcome.ok(spec.iid, "final health")
    await identities_unchanged()
    return outcome
