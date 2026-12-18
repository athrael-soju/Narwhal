"""Health and inference probes of engines suspected after failed legs."""

from __future__ import annotations

import asyncio
import logging
import math
from collections import Counter
from typing import TYPE_CHECKING, Any

import httpx

from ...engines.client import (
    EngineError,
    InferenceProbe,
    ProbeLeg,
    first_output_timeout,
    leg_failure_class,
)
from ...types import LEG_OVERLOAD, Role

if TYPE_CHECKING:
    from .routing import NarwhalRouter

log = logging.getLogger("narwhal.server")


class SuspectVerifier:
    """Verifier that probes suspect engines and clears or ejects them."""

    def __init__(self, router: NarwhalRouter) -> None:
        self.router = router
        self.sources: dict[str, set[str]] = {}
        self.verified_at: dict[str, float] = {}
        self.tasks: set[asyncio.Task[None]] = set()
        self.probes: Counter[tuple[str, str, str]] = Counter()

    def _probe_outcome(self, iid: str, kind: str, outcome: str, **fields: Any) -> None:
        if iid not in self.router.membership:
            return
        self.probes[(iid, kind, outcome)] += 1
        try:
            self.router.journal.write(
                {
                    "event": "engine_probe",
                    "at": self.router._clock(),
                    "iid": iid,
                    "kind": kind,
                    "outcome": outcome,
                    **fields,
                }
            )
        except Exception:
            log.exception("probe journal event write failed")

    def forget(self, iid: str) -> None:
        """Drop the probe state of an engine that left the membership."""
        self.sources.pop(iid, None)
        self.verified_at.pop(iid, None)
        for peers in self.sources.values():
            peers.discard(iid)
            if not peers:
                peers.add("")
        for key in [key for key in self.probes if key[0] == iid]:
            del self.probes[key]

    def probe_counts(self) -> list[dict[str, Any]]:
        """Probe counts by engine, kind and outcome."""
        return [
            {"iid": iid, "kind": kind, "outcome": outcome, "count": count}
            for (iid, kind, outcome), count in sorted(self.probes.items())
        ]

    def leg_failed(
        self,
        iid: str,
        exc: BaseException,
        *,
        prefill_iid: str | None = None,
        decode_leg: bool = False,
    ) -> None:
        """Record a failed leg against an engine and start the verification that it calls for."""
        if isinstance(exc, httpx.PoolTimeout):
            log.info("%s leg waited out the local HTTP pool; no breaker evidence", iid)
            return
        if iid not in self.router.membership:
            return
        if prefill_iid is not None and prefill_iid not in self.router.membership:
            prefill_iid = None
        status = exc.status if isinstance(exc, EngineError) else 500
        if 400 <= status < 500 and status not in (401, 408, 429):
            self.router.scheduler.record_answer(iid, "transport")
            return
        klass = (
            "stream"
            if decode_leg and isinstance(exc, httpx.ReadTimeout)
            else leg_failure_class(exc)
        )
        if klass is None:
            return
        if decode_leg and first_output_timeout(exc):
            klass = LEG_OVERLOAD
        if klass == "stream":
            self.sources.setdefault(iid, set()).add(prefill_iid or "")
        verdict = self.router.scheduler.record_failure(iid, klass)
        if verdict == "eject":
            log.warning(
                "ejected %s after %d consecutive %s failures; it takes no "
                "dispatch until readmission succeeds",
                iid,
                self.router.scheduler.availability.eject_after,
                klass,
            )
        elif verdict in ("verify_health", "verify_inference"):
            if verdict == "verify_inference":
                self.router.scheduler.inference_suspects.add(iid)
                if not self.router.scheduler.quarantine(iid, math.inf):
                    log.warning(
                        "%s stays live during inference verification: it alone serves its role", iid
                    )
            key = (iid, verdict)
            if key not in self.router.scheduler.verifying:
                self.router.scheduler.verifying.add(key)
                self.start(iid, verdict)

    def start(self, iid: str, kind: str) -> None:
        """Start a background verification of an engine."""
        task = asyncio.create_task(self._verify_suspect(iid, kind))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _verify_suspect(self, iid: str, kind: str) -> None:
        try:
            inst = self.router.monitor.instances.get(iid)
            if inst is None:
                return
            if kind == "verify_inference":
                await self.verify_inference(iid, inst.url)
            else:
                await self._verify_health(iid, inst.url)
        except Exception:
            log.exception("verification failed for %s; existing hold retained", iid)
        finally:
            self.verified_at[iid] = self.router._clock()
            self.router.scheduler.verifying.discard((iid, kind))

    async def _verify_health(self, iid: str, url: str) -> None:
        from ...runtime.lifecycle.identity import allow_profile_recovery

        verdict = await self.router.engines.healthy(url)
        if verdict is None:
            self._probe_outcome(iid, "verify_health", "inconclusive")
            log.info(
                "suspect %s probe inconclusive (control pool busy or router out of local "
                "resources); verdict deferred",
                iid,
            )
            return
        self._probe_outcome(iid, "verify_health", "passed" if verdict else "failed")
        if verdict:
            if not await allow_profile_recovery(self.router, iid):
                return
            self.router.scheduler.record_answer(iid, "health")
            log.info("suspect %s passed health verification; health failure classes cleared", iid)
            return
        if (
            iid in self.router.scheduler.ejected
            or iid in self.router.scheduler.availability.unattested
        ):
            return
        if not self.router.scheduler.role_covered_without(iid):
            log.warning("%s stays live after a failed /health probe: it alone serves its role", iid)
            return
        if self.router.scheduler.eject(iid, "health_probe"):
            log.warning("ejected %s: timeout-shaped failures and /health did not answer", iid)

    async def verify_inference(self, iid: str, url: str) -> None:
        """Probe an engine over each recorded handoff path and clear it when all pass."""
        from ...runtime.lifecycle.identity import allow_profile_recovery

        sources = self.sources.get(iid, {""}).copy()
        for source in sorted(sources):
            if not await self._verify_path(iid, url, source):
                return
        if sources != self.sources.get(iid, {""}):
            return
        if not await allow_profile_recovery(self.router, iid):
            return
        if sources != self.sources.get(iid, {""}):
            return
        self.sources.pop(iid, None)
        self.router.scheduler.record_answer(iid, "verification")
        log.info("suspect %s passed inference verification; failures cleared", iid)

    def producers(self, iid: str, recorded: str) -> list[str]:
        """Producers to try for an inference probe of a suspect, the recorded one first."""
        scheduler = self.router.scheduler
        if not recorded and not scheduler.availability.roles_bound:
            return [""]
        apart = {iid, *scheduler.other_builds(iid)}
        live = scheduler.role_pool(Role.PREFILL, scheduler.live_instances(exclude=apart))
        order = [recorded] if any(inst.iid == recorded for inst in live) else []
        others = sorted(
            (inst for inst in live if inst.iid != recorded),
            key=lambda inst: (
                self.router.stale_handoff(inst.iid, iid),
                len(inst.prefill),
                inst.iid,
            ),
        )
        if others:
            order.append(others[0].iid)
        if scheduler.availability.roles_bound:
            return order or [""]
        return [*order, ""]

    async def _verify_path(self, iid: str, url: str, recorded: str) -> bool:
        scheduler = self.router.scheduler
        suspect = self.router.monitor.instances.get(iid)
        role = suspect.role if suspect is not None else None
        if scheduler.availability.roles_bound and role is Role.PREFILL:
            return await self._verify_producer(iid, url)
        for producer in self.producers(iid, recorded):
            if iid in scheduler.availability.switching:
                return self._switching(iid)
            if not producer and scheduler.availability.roles_bound:
                return self._no_peer(iid, "producer", recorded_producer=recorded or None)
            inst = self.router.monitor.instances.get(producer) if producer else None
            self.router.monitor.sent(iid, *([producer] if producer else []))
            self.router.note_handoff(producer, iid)
            probe = await self.router.engines.probe_inference(
                url,
                prefill_url=inst.url if inst is not None else None,
                deadline_s=self.router.cfg.probe_deadline_s(),
                producer=self.router.launches.get(producer or iid),
            )
            fields = {"producer": producer or None, "recorded_producer": recorded or None}
            if (
                producer
                and probe is not None
                and probe.prefill.failed is not None
                and probe.decode.inconclusive
            ):
                self._peer_failed(iid, "producer", producer, probe.prefill.failed, **fields)
                continue
            return self._resolve_inference_probe(iid, probe, role, **fields)
        return False

    async def _verify_producer(self, iid: str, url: str) -> bool:
        scheduler = self.router.scheduler
        apart = {iid, *scheduler.other_builds(iid)}
        consumers = sorted(
            scheduler.role_pool(Role.DECODE, scheduler.live_instances(exclude=apart)),
            key=lambda inst: (
                self.router.stale_handoff(iid, inst.iid),
                len(inst.decode),
                inst.iid,
            ),
        )
        for consumer in consumers:
            if iid in scheduler.availability.switching:
                return self._switching(iid)
            self.router.monitor.sent(iid, consumer.iid)
            self.router.note_handoff(iid, consumer.iid)
            probe = await self.router.engines.probe_inference(
                consumer.url,
                prefill_url=url,
                deadline_s=self.router.cfg.probe_deadline_s(),
                producer=self.router.launches.get(iid),
            )
            fields = {"consumer": consumer.iid}
            if probe is None:
                return self._resolve_inference_probe(iid, probe, Role.PREFILL, **fields)
            prefill, decode = probe.prefill, probe.decode
            if prefill.failed is None and not prefill.inconclusive and decode.failed is not None:
                self._peer_failed(iid, "consumer", consumer.iid, decode.failed, **fields)
                continue
            own = InferenceProbe(
                prefill=prefill,
                decode=decode if prefill.failed is None else ProbeLeg(),
            )
            return self._resolve_inference_probe(iid, own, Role.PREFILL, **fields)
        return self._no_peer(iid, "consumer")

    def _switching(self, iid: str, **fields: Any) -> bool:
        self._probe_outcome(iid, "verify_inference", "inconclusive", reason="switching", **fields)
        log.info("suspect %s is changing roles; inference verdict deferred", iid)
        return False

    def _no_peer(self, iid: str, peer: str, **fields: Any) -> bool:
        self._probe_outcome(iid, "verify_inference", "inconclusive", reason=f"no_{peer}", **fields)
        log.info("suspect %s inference probe needs a live %s; verdict deferred", iid, peer)
        return False

    def _peer_failed(self, iid: str, peer: str, peer_iid: str, klass: str, **fields: Any) -> None:
        self._probe_outcome(
            iid, "verify_inference", f"{peer}_failed", **{f"{peer}_class": klass}, **fields
        )
        log.info(
            "suspect %s inference probe: %s %s leg failed %s; trying the next %s",
            iid,
            peer,
            peer_iid,
            klass,
            peer,
        )

    def _resolve_inference_probe(
        self, iid: str, probe: InferenceProbe | None, role: Role | None, **fields: Any
    ) -> bool:
        if probe is None:
            self._probe_outcome(iid, "verify_inference", "unavailable", **fields)
            log.warning("inference probe unavailable for %s; verification deferred", iid)
            return False
        legs = {"prefill": probe.prefill, "decode": probe.decode}
        if any(leg.inconclusive for leg in legs.values()):
            self._probe_outcome(iid, "verify_inference", "inconclusive", **fields)
            if probe.decode.inconclusive and probe.prefill.failed is not None:
                log.info(
                    "suspect %s inference probe inconclusive: producer leg failed %s, "
                    "decode leg untested; verdict deferred",
                    iid,
                    probe.prefill.failed,
                )
            else:
                log.info(
                    "suspect %s inference probe inconclusive (control pool busy or router out "
                    "of local resources); verdict deferred",
                    iid,
                )
            return False
        failed = {name: leg.failed for name, leg in legs.items() if leg.failed is not None}
        if not failed:
            self._probe_outcome(iid, "verify_inference", "passed", **fields)
            return True
        suspect = self.router.monitor.instances.get(iid)
        moved = (
            self.router.scheduler.availability.roles_bound
            and suspect is not None
            and suspect.role is not role
        )
        if moved or iid in self.router.scheduler.availability.switching:
            return self._switching(iid, **fields)
        self._probe_outcome(
            iid,
            "verify_inference",
            "failed",
            **{f"{name}_class": klass for name, klass in sorted(failed.items())},
            **fields,
        )
        detail = ", ".join(f"{name} leg failed {klass}" for name, klass in sorted(failed.items()))
        if not self.router.scheduler.role_covered_without(iid):
            self.router.scheduler.release_hold(iid, "uncovered")
            log.warning(
                "%s stays live after a failed inference probe (%s): it alone serves its role",
                iid,
                detail,
            )
            return False
        if self.router.scheduler.eject(iid, "inference_probe"):
            log.warning("ejected %s: inference probe failed (%s)", iid, detail)
        else:
            log.warning("already ejected %s: inference probe failed (%s)", iid, detail)
        return False
