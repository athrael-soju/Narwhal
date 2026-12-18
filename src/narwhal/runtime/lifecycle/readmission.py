"""Validation checks that an engine passes before it returns to service."""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import httpx

from ...config import EngineSpec, FleetConfig
from ...engines.attestation import (
    EngineIdentity,
    attested_launch,
    fetch_spec_identity,
    model_disagreement,
    model_identity,
    new_nonce,
    read_attestation,
)
from ...engines.builds import NEXT
from ...engines.client import EngineError
from ...engines.stream import sse_token_count
from ...engines.validation import recovery_pairs, validation_pairs
from ...engines.wire import LocalFailure, local_failure
from ...profiling.calibration import next_build_problem
from ...profiling.generation import binding_digest, profile_generation_problems
from ...profiling.store import ProfileStore
from ...types import Instance, Role
from .identity import attest_member
from .records import LifecycleError, ValidationOutcome

if TYPE_CHECKING:
    from ...serving.router.routing import NarwhalRouter


def role_bound_pairs(target: str, role: Role, live: list[Instance]) -> list[tuple[str, str]]:
    """Producer and consumer pair that tests an engine against a live peer in the opposite role."""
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
    """Process or attestation change seen during validation."""

    pass


READ_ERRORS = (httpx.HTTPError, OSError, ValueError, KeyError, TypeError)


def _local(exc: BaseException) -> bool:
    """Whether a read failed for lack of the router's resources, re-raising another OSError."""
    if local_failure(exc):
        return True
    if isinstance(exc, OSError):
        raise exc
    return False


async def validate_readmission(
    router: NarwhalRouter,
    engines: list[str],
    *,
    wave: bool,
    transport: httpx.AsyncBaseTransport | None = None,
    candidates: Sequence[EngineSpec] = (),
    profiles: ProfileStore | None = None,
) -> ValidationOutcome:
    """Run the readmission checks on members or joining candidates and return each result."""
    gates = _Readmission(router, engines, wave, transport, tuple(candidates), profiles)
    return await gates.run()


class _Readmission:
    """One readmission validation, from attestation to the fabric handoff."""

    def __init__(
        self,
        router: NarwhalRouter,
        engines: list[str],
        wave: bool,
        transport: httpx.AsyncBaseTransport | None,
        candidates: tuple[EngineSpec, ...],
        profiles: ProfileStore | None,
    ) -> None:
        self.router = router
        self.engines = engines
        self.wave = wave
        self.transport = transport
        self.candidates = candidates
        self.candidate_ids = {spec.iid for spec in candidates}
        self.store = router.profiles if profiles is None else profiles
        self.cfg: FleetConfig = router.cfg
        self.outcome = ValidationOutcome()
        self.by_id: dict[str, EngineSpec] = {}
        self.targets: list[EngineSpec] = []
        self.participants: list[EngineSpec] = []
        self.pairs: list[tuple[str, str]] = []
        self.identities: dict[str, EngineIdentity] = {}
        self.fingerprint = ""

    async def run(self) -> ValidationOutcome:
        """Run the checks, and restore the build recorded for each engine if one fails."""
        builds = self.router.builds
        earlier = {iid: builds.contract(builds.build(iid)) for iid in self.engines}
        outcome = await self._validate()
        if not outcome.passed:
            restored = [builds.record(iid, contract) for iid, contract in earlier.items()]
            if any(restored):
                self.router.sync_builds()
        return outcome

    async def _validate(self) -> ValidationOutcome:
        outcome = self.outcome
        if not self._policy_allows():
            return outcome
        await self._learn_build()
        if (not self.wave and not self._next_build_covered()) or not self._plan():
            return outcome
        for spec in self.targets:
            self.router.trust.revoke(spec.url)
        loaded: dict[str, dict[str, Any]] = {}
        try:
            async with httpx.AsyncClient(
                timeout=self.cfg.health_timeout_s, transport=self.transport
            ) as client:
                for spec in self.participants:
                    await self._attest(client, spec, loaded)
                self._compare_models(loaded)
                for spec in self.targets:
                    await self._check_target(client, spec)
        except OSError as exc:
            if not local_failure(exc):
                raise
            for iid in self.engines:
                outcome.fail_local(iid, f"validation could not start: {exc}")
        if outcome.failures or not self._next_build_covered() or not self._wave_paired():
            return outcome
        body = {
            "model": self.cfg.model,
            "prompt": "narwhal lifecycle fabric check",
            "max_tokens": 2,
            "temperature": 0.0,
            **self.router.engines.dialect.decode_probe_extras(2),
        }
        if not self._fabric_pairs() or not self._same_build_pairs():
            return outcome
        for source, target in self.pairs:
            if not await self._handoff(source, target, body):
                return outcome
        if outcome.failures:
            return outcome
        for spec in self.targets:
            healthy = await self.router.engines.healthy(spec.url)
            if healthy is None:
                outcome.fail_local(spec.iid, "final health check could not run")
            elif not healthy:
                outcome.fail(spec.iid, "final health failed after fabric validation")
            else:
                outcome.ok(spec.iid, "final health")
        await self._identities_unchanged()
        return outcome

    def _fail_all(self, reason: str) -> bool:
        for iid in self.engines:
            self.outcome.fail(iid, reason)
        return False

    def _policy_allows(self) -> bool:
        router, engines = self.router, self.engines
        if self.cfg.engine_restart_policy == "whole_wave":
            if not self.wave or set(engines) != set(router.membership.ids):
                return self._fail_all("engine_restart_policy requires whole-wave readmission")
            if any(
                not router.lifecycle.records[iid].restart_required
                or router.lifecycle.records[iid].old_process_start is None
                for iid in engines
            ):
                return self._fail_all(
                    "whole-wave recovery requires recorded pre-restart identities"
                )
        contract = self.cfg.engine_contract
        if contract is None or self.cfg.contract_missing():
            return self._fail_all("readmission requires a complete engine_contract")
        self.fingerprint = contract.fingerprint()
        return True

    async def _learn_build(self) -> None:
        """Attest a bound member first, so the router picks fabric check peers of its build."""
        router = self.router
        if self.wave or self.candidates or router.builds.next is None:
            return
        for iid in self.engines:
            if iid in router.membership and router.builds.alternate(iid) is not None:
                spec = router.membership.spec(iid)
                router.trust.revoke(spec.url)
                # _attest attests the engine again and reports its failures.
                with contextlib.suppress(*READ_ERRORS):
                    await attest_member(router, spec, transport=self.transport)

    def _next_build_covered(self) -> bool:
        """Whether the calibration covers the next build, failing each target on that build."""
        builds = self.router.builds
        if builds.next is None:
            return True
        upgraded = [iid for iid in self.engines if builds.build(iid) == NEXT]
        if not upgraded:
            return True
        specs = builds.running([*self.router.membership.specs, *self.candidates], NEXT)
        problem = next_build_problem(self.cfg, builds.next, specs)
        for iid in upgraded if problem else ():
            self.outcome.fail(iid, problem)
        return not problem

    def _plan(self) -> bool:
        router, engines, candidates = self.router, self.engines, self.candidates
        by_id = self.by_id = router.membership.by_id()
        if candidates:
            if self.wave or engines != [spec.iid for spec in candidates]:
                raise LifecycleError("joining engines are validated alone or as one pair")
            by_id.update((spec.iid, spec) for spec in candidates)
        targets = self.targets = [by_id[iid] for iid in engines]
        builds = router.builds
        if self.wave:
            self.participants = targets
            self.pairs = self._wave_pairs()
        elif len(candidates) == 2:
            producer, consumer = sorted(candidates, key=lambda spec: spec.role is not Role.PREFILL)
            self.participants = targets
            self.pairs = [(producer.iid, consumer.iid)]
        else:
            live = router.scheduler.live_instances(exclude=set(engines))
            if builds.next is not None:
                own = builds.build(targets[0].iid)
                live = [peer for peer in live if builds.build(peer.iid) == own]
            if router.scheduler.availability.roles_bound:
                role = (
                    candidates[0].role
                    if candidates
                    else router.monitor.instances[targets[0].iid].role
                )
                target = targets[0].iid
                live.sort(
                    key=lambda peer: (
                        router.stale_handoff(target, peer.iid)
                        if role is Role.PREFILL
                        else router.stale_handoff(peer.iid, target)
                    )
                )
                self.pairs = role_bound_pairs(target, role, live)
                if not self.pairs:
                    return self._fail_all("fabric validation requires a peer in the opposite role")
            else:
                try:
                    self.pairs = _single_pairs(targets[0], [by_id[inst.iid] for inst in live])
                except LifecycleError as exc:
                    self.outcome.fail(targets[0].iid, str(exc))
                    return False
            peer_ids = {iid for pair in self.pairs for iid in pair} - set(engines)
            self.participants = targets + [by_id[iid] for iid in sorted(peer_ids)]
        participant_ids = {spec.iid for spec in self.participants}
        if len(router.membership) == 1 and not candidates:
            self.outcome.ok(engines[0], "fabric not applicable: single-engine fleet")
        elif len(participant_ids) < 2 or not self.pairs:
            return self._fail_all("fabric validation requires an eligible peer")
        return True

    def _wave_pairs(self) -> list[tuple[str, str]]:
        """Fabric check pairs among the engines of a wave, within each build."""
        builds = self.router.builds
        groups: dict[str, list[EngineSpec]] = {}
        for spec in self.participants:
            groups.setdefault(builds.build(spec.iid), []).append(spec)
        return [pair for group in groups.values() for pair in validation_pairs(group)]

    def _wave_paired(self) -> bool:
        """Whether each engine of a wave has a peer of the build that it attested."""
        router = self.router
        if not self.wave or router.builds.next is None or len(router.membership) == 1:
            return True
        self.pairs = self._wave_pairs()
        paired = {iid for pair in self.pairs for iid in pair}
        for iid in self.engines:
            if iid not in paired:
                self.outcome.fail(iid, "fabric validation requires a peer of its build in the wave")
        return paired.issuperset(self.engines)

    async def _attest(
        self, client: httpx.AsyncClient, spec: EngineSpec, loaded: dict[str, dict[str, Any]]
    ) -> None:
        router, outcome, engines = self.router, self.outcome, self.engines
        healthy = await router.engines.healthy(spec.url)
        if healthy is None:
            outcome.fail_local(spec.iid, "health check could not run")
            return
        if not healthy:
            outcome.fail(spec.iid, "health did not answer 200")
            return
        outcome.ok(spec.iid, "health")
        if not spec.attestation_url:
            router.trust.revoke(spec.url)
            outcome.fail(spec.iid, "attestation_url is not configured")
            return
        nonce = new_nonce()
        try:
            payload = await read_attestation(
                spec, timeout_s=self.cfg.health_timeout_s, client=client, nonce=nonce
            )
        except READ_ERRORS as exc:
            if _local(exc):
                outcome.fail_local(
                    spec.iid, f"could not read the attestation: {type(exc).__name__}"
                )
                return
            router.trust.revoke(spec.url)
            outcome.fail(spec.iid, f"attestation unreadable: {type(exc).__name__}")
            return
        try:
            attested = await attest_member(
                router,
                spec,
                transport=self.transport,
                payload=payload,
                nonce=nonce,
                identify=fetch_spec_identity,
            )
        except READ_ERRORS as exc:
            if _local(exc):
                outcome.fail_local(
                    spec.iid, f"could not read the process identity: {type(exc).__name__}"
                )
                return
            router.trust.revoke(spec.url)
            outcome.fail(spec.iid, f"process identity unreadable: {type(exc).__name__}")
            return
        identity = attested.identity
        self.identities[spec.iid] = identity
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
            outcome.fail(spec.iid, "attestation: " + "; ".join(attested.failures))
            return
        if spec.iid in engines or spec.iid not in router.scheduler.ejected:
            router.trust.grant(spec.url, identity.process_start_time_seconds)
        built = router.builds.contract(router.builds.build(spec.iid))
        outcome.ok(spec.iid, f"attestation {built.fingerprint() if built else self.fingerprint}")
        if spec.iid in engines:
            loaded[spec.iid] = model_identity(attested_launch(payload))
        router.attested(spec.iid, payload, candidate=spec.iid in self.candidate_ids)
        if spec.iid in self.candidate_ids:
            switched = await router.switch_spec_role(spec, spec.role)
        elif spec.iid in engines:
            switched = await router.resume_role(spec.iid)
        else:
            switched = None
        if isinstance(switched, LocalFailure):
            outcome.fail_local(spec.iid, f"role switch could not run: {switched}")
        elif switched:
            outcome.fail(spec.iid, f"role switch failed: {switched}")
        problems = profile_generation_problems(
            self.store, spec.iid, binding_digest(payload), contract=True
        )
        for problem in problems:
            outcome.fail(spec.iid, problem)
        if not problems:
            outcome.ok(spec.iid, "profile generation")
        if not router.trust.allows(spec.url):
            outcome.fail(spec.iid, "engine is not attested for its current process")
            return
        try:
            headers = router.engines._auth(None, spec.url)
            models = await client.get(
                f"{spec.url}/v1/models",
                headers=headers,
                extensions=router.engines.guard(spec.url, headers),
            )
            models.raise_for_status()
            names = [entry["id"] for entry in models.json().get("data", [])]
        except READ_ERRORS as exc:
            if _local(exc):
                outcome.fail_local(spec.iid, f"could not read the model list: {type(exc).__name__}")
            else:
                outcome.fail(spec.iid, f"model list unreadable: {type(exc).__name__}")
        else:
            if self.cfg.model not in names:
                outcome.fail(spec.iid, f"serves {names}, expected {self.cfg.model}")
            else:
                outcome.ok(spec.iid, "model")

    def _compare_models(self, loaded: dict[str, dict[str, Any]]) -> None:
        router, scheduler = self.router, self.router.scheduler
        references = {
            iid: model_identity(router.launches[iid])
            for iid in router.membership.ids
            if iid not in self.engines
            and iid in router.launches
            and iid not in scheduler.ejected
            and iid not in scheduler.draining
        }
        if references or len(loaded) > 1:
            for iid, model in loaded.items():
                compared = {**references, iid: model} if references else loaded
                if disagreement := model_disagreement(compared):
                    self.outcome.fail(iid, f"model identity: {disagreement}")
                else:
                    self.outcome.ok(iid, "model identity")

    async def _check_target(self, client: httpx.AsyncClient, spec: EngineSpec) -> None:
        router, outcome, cfg = self.router, self.outcome, self.cfg
        target_identity = self.identities.get(spec.iid)
        record = router.lifecycle.records.get(spec.iid)
        restart_required = record is not None and record.restart_required
        if target_identity is None:
            return
        if restart_required and target_identity.process_start_time_seconds <= float(
            (record.old_process_start if record is not None else None) or 0.0
        ):
            outcome.fail(spec.iid, "engine process did not restart after drain")
            return
        outcome.starts[spec.iid] = target_identity.process_start_time_seconds
        outcome.ok(
            spec.iid,
            "new process identity" if restart_required else "process identity",
        )
        if router.engines.kv.concurrent or not router.trust.allows(spec.url):
            return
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
        except READ_ERRORS as exc:
            if _local(exc):
                outcome.fail_local(
                    spec.iid, f"generation check could not run: {type(exc).__name__}"
                )
            else:
                outcome.fail(spec.iid, f"generation failed: {type(exc).__name__}")
        else:
            outcome.ok(spec.iid, "generation")

    async def _identities_unchanged(self) -> bool:
        router, outcome, cfg = self.router, self.outcome, self.cfg
        identity_failed = False
        for spec in self.participants:
            try:
                nonce = new_nonce()
                payload = await read_attestation(
                    spec, timeout_s=cfg.health_timeout_s, transport=self.transport, nonce=nonce
                )
                attested = await attest_member(
                    router,
                    spec,
                    transport=self.transport,
                    payload=payload,
                    nonce=nonce,
                    identify=fetch_spec_identity,
                )
                if attested.identity != self.identities[spec.iid]:
                    router.trust.revoke(spec.url)
                    raise _Changed("process changed during validation")
                if attested.failures:
                    raise _Changed("attestation changed during validation")
                problems = profile_generation_problems(
                    self.store, spec.iid, binding_digest(payload), contract=True
                )
                for problem in problems:
                    outcome.fail(spec.iid, problem)
                if problems:
                    router.scheduler.eject(spec.iid, "profile_generation")
            except READ_ERRORS as exc:
                if _local(exc):
                    outcome.fail_local(
                        spec.iid,
                        f"could not read the identity during validation: {type(exc).__name__}",
                    )
                    continue
                identity_failed = True
                outcome.fail(
                    spec.iid,
                    f"identity changed or unavailable during validation: {type(exc).__name__}",
                )
                if (
                    not self.candidates
                    or spec.iid in self.candidate_ids
                    or isinstance(exc, _Changed)
                ):
                    router.scheduler.eject(spec.iid, "process_identity")
        if identity_failed and cfg.engine_restart_policy == "whole_wave":
            router.lifecycle.require_restart_wave(
                "process identity changed during validation", reset=True
            )
        return not outcome.failures

    def _fabric_pairs(self) -> bool:
        router = self.router
        if not router.scheduler.availability.roles_bound:
            return True
        roles = {iid: inst.role for iid, inst in router.monitor.instances.items()}
        roles.update((spec.iid, spec.role) for spec in self.candidates)
        self.pairs = [
            (source, target)
            for source, target in self.pairs
            if roles.get(source) is Role.PREFILL and roles.get(target) is Role.DECODE
        ]
        if not self.pairs:
            return self._fail_all("fabric validation requires a peer in the opposite role")
        return True

    def _same_build_pairs(self) -> bool:
        builds = self.router.builds
        crossed = [
            (source, target)
            for source, target in self.pairs
            if builds.build(source) != builds.build(target)
        ]
        for source, target in crossed:
            detail = f"fabric {source}->{target}: the engines run different builds"
            self.outcome.fail(source, detail)
            self.outcome.fail(target, detail)
        return not crossed

    async def _refresh_path(self, source: str, target: str) -> str | None:
        router = self.router
        waiting = router.transfer_refresh.waiting
        waiting.discard(source)
        record = router.lifecycle.records.get(source) if source in self.engines else None
        restarted = record is not None and record.restart_required
        if not router.stale_handoff(source, target) or restarted:
            return None
        if target not in self.engines:
            waiting.add(source)
            return f"{target} must refresh its transfer state for {source}"
        error = await router.refresh_transfer_state(target)
        return None if error is None else f"transfer state refresh for {target} failed: {error}"

    async def _handoff(self, source: str, target: str, body: dict[str, Any]) -> bool:
        router, cfg, outcome, by_id = self.router, self.cfg, self.outcome, self.by_id
        if not await self._identities_unchanged():
            return False
        error = await self._refresh_path(source, target)
        if error is not None:
            outcome.fail(source, error)
            outcome.fail(target, error)
            return False
        router.role_switch.record_handoff(by_id[source].url, by_id[target].url)
        try:
            router.monitor.sent(source, target)
            handoff = await router.engines.start_handoff(
                by_id[source].url,
                "/v1/completions",
                body,
                {},
                producer=router.launches.get(source),
            )
            if not await self._identities_unchanged():
                await handoff.settle(cancel=True)
                handoff.close()
                return False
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
            if local_failure(exc):
                outcome.fail_local(source, detail)
                outcome.fail_local(target, detail)
            else:
                outcome.fail_fabric(source, detail)
                outcome.fail_fabric(target, detail)
        else:
            outcome.ok(source, f"fabric produce to {target}")
            outcome.ok(target, f"fabric consume from {source}")
        return True
