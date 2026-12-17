"""Acceptance, promotion and withdrawal of the next engine build."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ...config import EngineContract
from ...config.validation import contract_problems
from ...contracts import ENGINE_BUILDS, versioned
from ...engines.builds import NEXT, build_problem
from ...profiling.calibration import next_build_problem
from .join import IID
from .records import LifecycleError

if TYPE_CHECKING:
    from ...serving.router.routing import NarwhalRouter


def builds_document(router: NarwhalRouter, *, error: str = "") -> dict[str, Any]:
    """Versioned document of the accepted engine builds and the build of each member."""
    builds = router.builds
    current, upcoming = builds.current, builds.next
    return versioned(
        ENGINE_BUILDS,
        {
            "current": (
                None
                if current is None
                else {"fingerprint": current.fingerprint(), "contract": current.fields()}
            ),
            "next": (
                None
                if upcoming is None
                else {
                    "fingerprint": upcoming.fingerprint(),
                    "contract": upcoming.fields(),
                    "engines": list(builds.bound),
                }
            ),
            "engines": {iid: builds.build(iid) for iid in router.membership.ids},
            "error": error,
        },
    )


def engines_problem(engines: list[str]) -> str:
    """Problem with the engine IDs bound to a next build, or an empty string."""
    if not engines:
        return "engines must name at least one engine"
    if any(not IID.fullmatch(iid) for iid in engines):
        return "each engine ID must hold only letters, digits, '.', '_' and '-'"
    if len(set(engines)) != len(engines):
        return "engines names an engine twice"
    return ""


def accept_build(router: NarwhalRouter, contract: EngineContract, engines: list[str]) -> None:
    """Accept a next build bound to the named engines, or raise the reason it is refused."""
    cfg, builds = router.cfg, router.builds
    if router.standby_peer or router.lease is not None:
        raise LifecycleError(
            "accepting an engine build requires a router without a lease (--lease-path, "
            "--kubernetes-lease or --lease-url) or a standby peer (--standby-of)"
        )
    if cfg.engine_restart_policy == "whole_wave":
        raise LifecycleError("engine_restart_policy whole_wave changes engines only as one wave")
    if cfg.engine_contract is None or cfg.contract_missing() or builds.current is None:
        raise LifecycleError("accepting an engine build requires a complete engine_contract")
    attested = cfg.attested_fields()
    if problems := contract_problems(contract, attested, cfg.backend, "contract"):
        raise LifecycleError("; ".join(problems))
    if problem := build_problem(builds.current, contract, attested):
        raise LifecycleError(problem)
    if builds.next is not None and builds.next != contract:
        raise LifecycleError("withdraw the accepted next build before accepting another")
    if dropped := sorted(builds.on_next - set(engines)):
        raise LifecycleError(
            f"engines that run the next build must stay bound to it: {', '.join(dropped)}"
        )
    if builds.next == contract and builds.bound == tuple(engines):
        return
    builds.accept(contract, engines)
    router.sync_builds()
    router.lifecycle._emit(
        "build_accepted", fingerprint=contract.fingerprint(), engines=list(engines)
    )


def promote_build(router: NarwhalRouter) -> None:
    """Make the next build the current one if every member runs it."""
    builds = router.builds
    if builds.next is None:
        raise LifecycleError("no next build is accepted")
    if behind := [iid for iid in router.membership.ids if builds.build(iid) != NEXT]:
        raise LifecycleError(
            "every member must run the next build, and these members run the current build: "
            f"{', '.join(behind)}"
        )
    if problem := next_build_problem(router.cfg, builds.next, router.membership.specs):
        raise LifecycleError(problem)
    contract = builds.promote()
    router.cfg.engine_contract = contract
    router.sync_builds()
    router.lifecycle._emit("build_promoted", fingerprint=contract.fingerprint())


def withdraw_build(router: NarwhalRouter) -> None:
    """Withdraw the next build if every member runs the current build."""
    builds = router.builds
    if builds.next is None:
        raise LifecycleError("no next build is accepted")
    if ahead := [iid for iid in router.membership.ids if builds.build(iid) == NEXT]:
        raise LifecycleError(
            f"remove the members that run the next build before withdrawing it: {', '.join(ahead)}"
        )
    fingerprint = builds.next.fingerprint()
    builds.withdraw()
    router.sync_builds()
    router.lifecycle._emit("build_withdrawn", fingerprint=fingerprint)
