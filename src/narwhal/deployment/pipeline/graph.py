"""Stage graph: scopes, stages and the facts whose changes rerun stages."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, NamedTuple

from narwhal.contracts import canonical_digest

INPUT = "input"
PRODUCT = "product"
LIVE = "live"
FACT_KINDS = (INPUT, PRODUCT, LIVE)

_STAGE_NAME = re.compile(r"[a-z][a-z0-9-]*")
_FACT_NAME = re.compile(r"[a-z][a-z0-9_]*")


@dataclass(frozen=True)
class Scope:
    """Kind of instance that a stage runs once for, such as a host or an engine."""

    name: str
    noun: str
    meaning: str
    single: bool = False


@dataclass(frozen=True)
class Relation:
    """Link from the instances of one scope to the instances of another."""

    name: str
    source: str
    target: str
    meaning: str


class Gate(NamedTuple):
    """Numbered group of stages that the deploy progress view shows under one heading."""

    number: int
    title: str


@dataclass(frozen=True)
class Stage:
    """Stage of a run, with its scope, prerequisites, products and recovery page."""

    name: str
    scope: str
    section: str
    page: str
    after: tuple[str, ...] = ()
    produces: tuple[str, ...] = ()
    capability: str | None = None
    reusable: bool = False
    concurrent: bool = False
    gate: Gate | None = None


@dataclass(frozen=True)
class Rerun:
    """Stage rerun by a changed fact, and the instances it reruns for."""

    stage: str
    via: str | None = None
    every: bool = False
    onward: bool = False
    note: str = ""
    besides: tuple[str, ...] = ()


@dataclass(frozen=True)
class Fact:
    """Input, product or live observation whose change reruns stages."""

    name: str
    kind: str
    scope: str
    change: str
    digest: str
    reruns: tuple[Rerun, ...]
    per_run: bool = False


class StageGraph:
    """Validated graph of stages and of the facts that rerun them."""

    def __init__(
        self,
        scopes: Iterable[Scope],
        relations: Iterable[Relation],
        stages: Iterable[Stage],
        facts: Iterable[Fact],
    ) -> None:
        self.scopes: dict[str, Scope] = _named(scopes, "scope")
        self.relations: dict[str, Relation] = _named(relations, "relation")
        self.stages: dict[str, Stage] = _named(stages, "stage")
        self.facts: dict[str, Fact] = _named(facts, "fact")
        self._producers: dict[str, str] = {}
        self._upstream: dict[str, frozenset[str]] = {}
        self._reruns: dict[str, tuple[Rerun, ...]] = {}
        self._validate()

    def order(self) -> tuple[str, ...]:
        """Stage names in run order."""
        return tuple(self.stages)

    def producer(self, fact: str) -> str:
        """Stage that produces a fact."""
        if fact not in self._producers:
            raise ValueError(f"fact {fact} has no producing stage")
        return self._producers[fact]

    def upstream(self, stage: str) -> frozenset[str]:
        """Stages that a stage runs after, directly or through other stages."""
        return self._upstream[stage]

    def downstream(self, stage: str) -> tuple[str, ...]:
        """Stages that run after a stage, directly or through other stages."""
        return tuple(name for name in self.stages if stage in self._upstream[name])

    def reruns(self, fact: str) -> tuple[Rerun, ...]:
        """Reruns of a fact, with each onward rerun expanded to the later stages."""
        return self._reruns[fact]

    def reruns_of(self, stage: str) -> tuple[tuple[Fact, Rerun], ...]:
        """Facts that rerun a stage, each with its rerun."""
        return tuple(
            (fact, rerun)
            for fact in self.facts.values()
            for rerun in self._reruns[fact.name]
            if rerun.stage == stage
        )

    def definition(self, stage: str) -> str:
        """Digest of the definition of a stage and of the facts that rerun it."""
        spec = self.stages[stage]
        return canonical_digest(
            {
                "stage": spec.name,
                "scope": spec.scope,
                "after": list(spec.after),
                "produces": list(spec.produces),
                "capability": spec.capability,
                "reruns": [
                    [fact.name, rerun.via, rerun.every] for fact, rerun in self.reruns_of(stage)
                ],
            }
        )

    def document(self) -> dict[str, Any]:
        """Graph as a JSON document."""
        return {
            "scopes": [vars(scope) for scope in self.scopes.values()],
            "relations": [vars(relation) for relation in self.relations.values()],
            "stages": [
                {**vars(stage), "after": list(stage.after), "produces": list(stage.produces)}
                for stage in self.stages.values()
            ],
            "facts": [
                {**vars(fact), "reruns": [vars(rerun) for rerun in fact.reruns]}
                for fact in self.facts.values()
            ],
        }

    def digest(self) -> str:
        """Digest of the graph document."""
        return canonical_digest(self.document())

    def _validate(self) -> None:
        for relation in self.relations.values():
            for end in (relation.source, relation.target):
                if end not in self.scopes:
                    raise ValueError(f"relation {relation.name} names unknown scope {end}")
            if relation.source == relation.target or self.scopes[relation.target].single:
                raise ValueError(f"relation {relation.name} must reach another, multiple scope")
        for stage in self.stages.values():
            self._validate_stage(stage)
        for fact in self.facts.values():
            self._validate_fact(fact)

    def _validate_stage(self, stage: Stage) -> None:
        if not _STAGE_NAME.fullmatch(stage.name):
            raise ValueError(f"stage name {stage.name!r} must match {_STAGE_NAME.pattern}")
        if stage.scope not in self.scopes:
            raise ValueError(f"stage {stage.name} has unknown scope {stage.scope}")
        if len(set(stage.after)) != len(stage.after):
            raise ValueError(f"stage {stage.name} repeats a stage in after")
        if stage.concurrent and (stage.reusable or self.scopes[stage.scope].single):
            raise ValueError(
                f"stage {stage.name} is concurrent, which a reusable stage or one of a single "
                "scope cannot be"
            )
        upstream: set[str] = set()
        for name in stage.after:
            if name not in self._upstream:
                raise ValueError(f"stage {stage.name} runs after {name}, not a stage before it")
            upstream |= {name, *self._upstream[name]}
        self._upstream[stage.name] = frozenset(upstream)
        for product in stage.produces:
            if product not in self.facts or self.facts[product].kind == INPUT:
                raise ValueError(f"stage {stage.name} produces {product}, not a product fact")
            if self.facts[product].scope != stage.scope:
                raise ValueError(f"stage {stage.name} produces {product} outside its scope")
            if product in self._producers:
                raise ValueError(f"fact {product} has two producing stages")
            if stage.reusable and self.facts[product].kind == LIVE:
                raise ValueError(
                    f"stage {stage.name} is reusable and produces live fact {product}, which "
                    "only its own run can observe"
                )
            self._producers[product] = stage.name

    def _validate_fact(self, fact: Fact) -> None:
        if not _FACT_NAME.fullmatch(fact.name):
            raise ValueError(f"fact name {fact.name!r} must match {_FACT_NAME.pattern}")
        if fact.kind not in FACT_KINDS:
            raise ValueError(f"fact {fact.name} kind must be one of {', '.join(FACT_KINDS)}")
        if fact.scope not in self.scopes:
            raise ValueError(f"fact {fact.name} has unknown scope {fact.scope}")
        if fact.kind == INPUT and not self.scopes[fact.scope].single:
            raise ValueError(f"input {fact.name} must belong to a single scope")
        if fact.per_run and fact.kind != INPUT:
            raise ValueError(f"fact {fact.name} is per run, which only an input can be")
        if fact.kind != INPUT and fact.name not in self._producers:
            raise ValueError(f"fact {fact.name} has no producing stage")
        if not fact.reruns:
            raise ValueError(f"fact {fact.name} reruns no stage")
        expanded: list[Rerun] = []
        for rerun in fact.reruns:
            self._validate_rerun(fact, rerun)
            expanded.append(Rerun(rerun.stage, rerun.via, rerun.every))
            if rerun.onward:
                expanded.extend(
                    Rerun(name)
                    for name in self.downstream(rerun.stage)
                    if name not in rerun.besides
                )
        if len({rerun.stage for rerun in expanded}) != len(expanded):
            raise ValueError(f"fact {fact.name} names a stage twice")
        self._reruns[fact.name] = tuple(expanded)

    def _validate_rerun(self, fact: Fact, rerun: Rerun) -> None:
        if rerun.stage not in self.stages:
            raise ValueError(f"fact {fact.name} reruns unknown stage {rerun.stage}")
        if rerun.onward and (rerun.via is not None or not self.scopes[fact.scope].single):
            raise ValueError(
                f"fact {fact.name} reruns onward from {rerun.stage}; "
                "only a single-scope fact without a relation can"
            )
        if rerun.besides and (
            not rerun.onward or not set(rerun.besides) <= set(self.downstream(rerun.stage))
        ):
            raise ValueError(
                f"fact {fact.name} can exclude only stages downstream of an onward rerun from "
                f"{rerun.stage}"
            )
        if rerun.every and (rerun.via is not None or rerun.onward):
            raise ValueError(f"fact {fact.name} reruns {rerun.stage} for every instance and more")
        if rerun.via is not None:
            relation = self.relations.get(rerun.via)
            if relation is None:
                raise ValueError(f"fact {fact.name} uses unknown relation {rerun.via}")
            if (relation.source, relation.target) != (fact.scope, self.stages[rerun.stage].scope):
                raise ValueError(
                    f"relation {rerun.via} does not lead from {fact.name} to {rerun.stage}"
                )
        if fact.kind == PRODUCT and rerun.stage == self._producers[fact.name] and not rerun.every:
            raise ValueError(
                f"product {fact.name} reruns {rerun.stage}, which produces it, only for every "
                "other instance"
            )
        if fact.kind != INPUT:
            producer = self._producers[fact.name]
            if rerun.stage != producer and producer not in self._upstream[rerun.stage]:
                raise ValueError(
                    f"fact {fact.name} reruns {rerun.stage}, which does not follow {producer}"
                )


def _named(items: Iterable[Any], kind: str) -> dict[str, Any]:
    listed = tuple(items)
    named = {item.name: item for item in listed}
    if len(named) != len(listed):
        raise ValueError(f"every {kind} needs a unique name")
    return named
