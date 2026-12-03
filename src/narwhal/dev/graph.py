"""Stage graphs of the local target, for launched engines and for engines that start directly."""

from __future__ import annotations

from dataclasses import replace

from ..deployment.pipeline import deploy_graph
from ..deployment.pipeline.graph import INPUT, LIVE, Fact, Rerun, Scope, Stage, StageGraph

PACKAGE_SECTION = "Writing the run's files"
VERIFY_SECTION = "Verifying the fleet"
LAUNCHED_PAGE = "reference/stages.md#engines-that-the-launcher-starts"
DIRECT_PAGE = "reference/stages.md#engines-that-start-directly"
TROUBLESHOOTING = {
    "engine-start": "troubleshooting/local.md#engine-start-fails",
    "router-start": "troubleshooting/local.md#router-start-fails",
    "verify": "troubleshooting/local.md#verify-fails",
}

RUN = deploy_graph.WORKSTATION
ENGINE = deploy_graph.ENGINE

SCOPES = (
    Scope(RUN, "run", "Once per run", single=True),
    Scope(ENGINE, "engine", "Once for each engine"),
)

_DEPLOY_STAGES = {stage.name: stage for stage in deploy_graph.STAGES}
_DEPLOY_FACTS = {fact.name: fact for fact in deploy_graph.FACTS}


def _stage(
    name: str,
    scope: str,
    page: str,
    after: tuple[str, ...] = (),
    produces: tuple[str, ...] = (),
) -> Stage:
    """Deploy stage of that name, with the scope, order and recovery page of the local target."""
    return replace(
        _DEPLOY_STAGES[name],
        scope=scope,
        page=TROUBLESHOOTING.get(name, page),
        after=after,
        produces=produces,
        reusable=False,
        concurrent=False,
    )


def _shared(name: str, stages: tuple[Stage, ...], scope: str | None = None) -> Fact:
    """Deploy fact of that name, with only the reruns of the local stages."""
    fact = _DEPLOY_FACTS[name]
    names = {stage.name for stage in stages}
    return replace(
        fact,
        scope=scope or fact.scope,
        reruns=tuple(rerun for rerun in fact.reruns if rerun.stage in names),
    )


def _package(page: str) -> Stage:
    return Stage("package", RUN, PACKAGE_SECTION, page)


def _verify() -> Stage:
    return Stage(
        "verify",
        RUN,
        VERIFY_SECTION,
        TROUBLESHOOTING["verify"],
        ("router-start",),
        ("verification",),
    )


def _verified(what: str) -> Fact:
    """Fact that reruns `verify` when the verified router restarted or is no longer ready."""
    return Fact(
        "verification",
        LIVE,
        RUN,
        "Verified router restarted or no longer ready",
        f"The router's process identity at verification, and its evidence: {what}",
        (Rerun("verify"),),
    )


def _router_restarted(stages: tuple[Stage, ...]) -> Fact:
    """Fact for a restarted router, which also reruns `verify`."""
    fact = _shared("router_identity", stages, scope=RUN)
    return replace(fact, reruns=(*fact.reruns, Rerun("verify")))


def _inputs(files: str) -> tuple[Fact, ...]:
    """Input facts whose change reruns every stage from `package` onward."""
    return (
        Fact(
            "instance",
            INPUT,
            RUN,
            "Instance settings",
            f"The SHA-256 of {files}",
            (Rerun("package", onward=True),),
        ),
        Fact(
            "release",
            INPUT,
            RUN,
            "Narwhal source",
            "The SHA-256 of the installed package's Python files",
            (Rerun("package", onward=True),),
        ),
        Fact(
            "engine_key",
            INPUT,
            RUN,
            "Engine API key",
            "The key in the fleet's `engine.engine_api_key_env` variable, or "
            "`NARWHAL_ENGINE_API_KEY`, as an HMAC under the run directory's `run.salt`",
            (Rerun("package", onward=True),),
        ),
    )


def _engines_restarted(reruns: tuple[Rerun, ...]) -> Fact:
    """Fact for an engine process that restarted."""
    return replace(
        _DEPLOY_FACTS["engine_identity"],
        scope=RUN,
        change="An engine process restarted",
        digest="Each engine's PID, boot ID and start ticks",
        reruns=reruns,
    )


LAUNCHED_STAGES = (
    _package(LAUNCHED_PAGE),
    _stage("engine-prepare", ENGINE, LAUNCHED_PAGE, ("package",), ("launch",)),
    _stage("engine-check", ENGINE, LAUNCHED_PAGE, ("engine-prepare",)),
    _stage("engine-start", RUN, LAUNCHED_PAGE, ("engine-check",), ("engine_identity",)),
    _stage(
        "attest-capture", ENGINE, LAUNCHED_PAGE, ("engine-start",), ("binding", "engine_contract")
    ),
    _stage("sidecar-start", ENGINE, LAUNCHED_PAGE, ("attest-capture",), ("sidecar_identity",)),
    _stage("finalize-fleet", RUN, LAUNCHED_PAGE, ("sidecar-start",)),
    _stage("profile", RUN, LAUNCHED_PAGE, ("finalize-fleet",)),
    _stage("router-start", RUN, LAUNCHED_PAGE, ("profile",), ("router_identity",)),
    _verify(),
)

LAUNCHED_FACTS = (
    *_inputs("`instance.json`, `template.json`, `fleet.json` and `engine-launch.json`"),
    Fact(
        "launch",
        LIVE,
        ENGINE,
        "Launch directory used by a start whose engines no longer all run",
        "The launch directory and the SHA-256 of its `launch.json`",
        (Rerun("engine-check"), Rerun("engine-start")),
    ),
    _engines_restarted(
        tuple(
            rerun
            for rerun in _shared("engine_identity", LAUNCHED_STAGES).reruns
            if rerun.stage != "router-start"
        )
    ),
    _shared("binding", LAUNCHED_STAGES),
    _shared("engine_contract", LAUNCHED_STAGES),
    _shared("sidecar_identity", LAUNCHED_STAGES),
    _router_restarted(LAUNCHED_STAGES),
    _verified(
        "KV evidence for every directed pair, a routed `2 + 3` that returned `5`, and the "
        "router and engine metrics"
    ),
)

DIRECT_STAGES = (
    _package(DIRECT_PAGE),
    _stage("engine-start", RUN, DIRECT_PAGE, ("package",), ("engine_identity",)),
    _stage("profile", RUN, DIRECT_PAGE, ("engine-start",)),
    _stage("router-start", RUN, DIRECT_PAGE, ("profile",), ("router_identity",)),
    _verify(),
)

DIRECT_FACTS = (
    *_inputs("`instance.json`, `template.json` and `fleet.json`"),
    _engines_restarted((Rerun("profile"), Rerun("router-start"))),
    _router_restarted(DIRECT_STAGES),
    _verified("one routed completion that returned text"),
)

LAUNCHED_GRAPH = StageGraph(SCOPES, (), LAUNCHED_STAGES, LAUNCHED_FACTS)
DIRECT_GRAPH = StageGraph(SCOPES, (), DIRECT_STAGES, DIRECT_FACTS)
