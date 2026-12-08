"""Runner of a stage graph over a run directory."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from narwhal.contracts import canonical_digest

from ...provision import reuse
from .. import run_record, stages
from ..graph import INPUT, LIVE, StageGraph
from ..run_record import (
    PASSED,
    TARGETS,
    key,
)
from . import freshness, run
from .context import StageContext
from .contract import (
    Action,
    Input,
    LiveCheck,
    Observer,
    Probe,
    Refreshed,
    RunResult,
    Stop,
    Topology,
    Unobserved,
    check_directory,
    check_source,
)

Place = Callable[[StageContext, Sequence[reuse.Evidence]], None]


def _unrecorded() -> Unobserved:
    # A record written before the stage produced the fact holds no value to compare.
    return Unobserved(None)


class Runner:
    """Stage graph bound to a run directory, with its actions, topology and probes."""

    def __init__(
        self,
        graph: StageGraph,
        directory: Path,
        *,
        target: str,
        revision: str,
        actions: Mapping[str, Action],
        topology: Topology,
        probes: Mapping[str, Probe],
        max_age: Mapping[str, float] | None = None,
        clock: Callable[[], float] = time.time,
        fingerprint: reuse.Fingerprint | None = None,
        place: Place | None = None,
        concurrency: int = 1,
        observer: Observer | None = None,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        if target not in TARGETS:
            raise ValueError(f"target must be one of {', '.join(TARGETS)}")
        if unknown := sorted(set(actions) - set(graph.stages)):
            raise ValueError(f"actions name unknown stages: {', '.join(unknown)}")
        live = {name for name, fact in graph.facts.items() if fact.kind == LIVE}
        if set(probes) != live:
            raise ValueError(f"probes must cover exactly the live facts: {', '.join(sorted(live))}")
        max_age = dict(max_age or {})
        if unknown := sorted(set(max_age) - live):
            raise ValueError(f"max_age names facts that are not live: {', '.join(unknown)}")
        if invalid := sorted(name for name, age in max_age.items() if not 0 < age < float("inf")):
            raise ValueError(f"max_age must be a positive number of seconds: {', '.join(invalid)}")
        self.graph = graph
        self.directory = directory
        self.target = target
        self.revision = revision
        self.actions = dict(actions)
        self.topology = topology
        self.probes = dict(probes)
        self.max_age = max_age
        self.clock = clock
        self.fingerprint = fingerprint
        self.place = place
        self.concurrency = concurrency
        self.observer = observer or Observer()

    def run(
        self,
        inputs: Mapping[str, Input],
        *,
        until: str | None = None,
        stop: Stop | None = None,
        reuse_from: Path | None = None,
    ) -> RunResult:
        """Run the stages under the lock of the run directory."""
        order = self._order(until)
        self._check_inputs(inputs)
        source = self._source(reuse_from)
        with contextlib.suppress(FileExistsError):
            self.directory.mkdir(mode=0o700)
        check_directory(self.directory)
        with run_record.locked(self.directory), stages.cancellation():
            return run.Run(self, inputs, until, order, stop=stop, source=source).execute()

    def plan(
        self,
        inputs: Mapping[str, Input],
        *,
        until: str | None = None,
        reuse_from: Path | None = None,
    ) -> RunResult:
        """Decide which stages a run would execute, without running them."""
        order = self._order(until)
        self._check_inputs(inputs)
        source = self._source(reuse_from)
        return run.Run(self, inputs, until, order, dry=True, source=source).execute()

    def _source(self, directory: Path | None) -> reuse.Source | None:
        if directory is None:
            return None
        check_source(directory, self.directory)
        return reuse.Source(directory, self.target)

    def _left(self) -> Callable[[Mapping[str, Any]], bool]:
        """Predicate for the entries of instances that left the fleet."""
        present: dict[str, set[str]] = {}

        def left(entry: Mapping[str, Any]) -> bool:
            if not entry["instance"] or entry["stage"] not in self.graph.stages:
                return False
            scope = self.graph.stages[entry["stage"]].scope
            if scope not in present:
                try:
                    present[scope] = set(self.topology.instances(scope))
                except (ValueError, OSError, LookupError):
                    present[scope] = set()
            # A Kubernetes fleet lists its engines only after discover passes.
            return bool(present[scope]) and entry["instance"] not in present[scope]

        return left

    def current_stages(
        self,
        record: Mapping[str, Any],
        left: Callable[[Mapping[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        """Recorded stages in graph order, without failures of instances that left the fleet."""
        left = left or self._left()
        rank = {name: index for index, name in enumerate(self.graph.order())}
        return {
            name: entry
            for name, entry in sorted(
                record["stages"].items(), key=lambda item: rank.get(item[1]["stage"], len(rank))
            )
            if entry["status"] == PASSED or not left(entry)
        }

    def inspect(
        self, *, refresh: bool, watcher: Any = None
    ) -> tuple[dict[str, Any], tuple[LiveCheck, ...]]:
        """Run record and the current state of each live fact of the passed stages."""
        if not (self.directory / run_record.RECORD).exists():
            raise ValueError(f"{self.directory} holds no run record; run narwhal deploy run")
        check_directory(self.directory)
        guard = run_record.locked(self.directory) if refresh else contextlib.nullcontext()
        with guard:
            record = run_record.read(self.directory)
            checks = []
            changed = False
            left = self._left()
            ordered = self.current_stages(record, left)
            live = [
                (name, entry, fact, spec.concurrent)
                for name, entry in ordered.items()
                if (spec := self.graph.stages.get(entry["stage"])) is not None
                and entry["status"] == PASSED
                for fact in spec.produces
                if self.graph.facts[fact].kind == LIVE
            ]
            if watcher is not None:
                watcher.planned([key(fact, entry["instance"]) for _, entry, fact, _ in live])

            def watched(name: str, call: Callable[[], Any]) -> Callable[[], Any]:
                if watcher is None:
                    return call

                def made() -> Any:
                    try:
                        return call()
                    finally:
                        watcher.checked(name)

                return made

            observed = self._observe(
                [
                    (
                        together,
                        watched(
                            key(fact, entry["instance"]),
                            run.bound_probe(
                                self.probes[fact], entry["instance"], entry["products"][fact]
                            )
                            if fact in entry["products"]
                            else _unrecorded,
                        ),
                    )
                    for _, entry, fact, together in live
                ]
            )
            for (name, entry, fact, _), (found, current) in zip(live, observed, strict=True):
                fact_key = key(fact, entry["instance"])
                unknown = not found or current is None or isinstance(current, Unobserved)
                if unknown and left(entry):
                    continue
                if not found:
                    checks.append(LiveCheck(fact_key, name, "unreadable", str(current)))
                    continue
                if fact not in entry["products"]:
                    checks.append(LiveCheck(fact_key, name, "not recorded"))
                elif isinstance(current, Unobserved):
                    checks.append(LiveCheck(fact_key, name, "not observed"))
                elif current is None:
                    checks.append(LiveCheck(fact_key, name, "gone"))
                elif isinstance(current, Refreshed) and not current.checked:
                    checks.append(LiveCheck(fact_key, name, "restarted, not checked"))
                elif isinstance(current, Refreshed):
                    checks.append(LiveCheck(fact_key, name, "restarted and checked"))
                    if refresh:
                        freshness.refresh_identity(
                            entry, fact_key, fact, current.value, self.clock()
                        )
                        changed = True
                elif canonical_digest(current) != canonical_digest(entry["products"][fact]):
                    checks.append(LiveCheck(fact_key, name, "changed"))
                else:
                    checks.append(LiveCheck(fact_key, name, "holds"))
            if changed:
                record["updated_at"] = time.time()
                with run.signals_held():
                    run_record.write(self.directory, record)
        return {**record, "stages": ordered}, tuple(checks)

    def _observe(self, calls: Sequence[tuple[bool, Callable[[], Any]]]) -> list[tuple[bool, Any]]:
        results: list[tuple[bool, Any]] = []
        batch: list[Callable[[], Any]] = []
        for index, (together, call) in enumerate(calls):
            batch.append(call)
            last = index + 1 == len(calls)
            if together and self.concurrency > 1 and not last and calls[index + 1][0]:
                continue
            results += run.at_once(batch, self.concurrency)
            batch = []
        return results

    def _order(self, until: str | None) -> tuple[str, ...]:
        order = self.graph.order()
        if until is not None:
            if until not in self.graph.stages:
                raise ValueError(f"unknown stage {until}")
            order = order[: order.index(until) + 1]
        if missing := [name for name in order if name not in self.actions]:
            raise ValueError(f"no action for stages: {', '.join(missing)}")
        return order

    def _check_inputs(self, inputs: Mapping[str, Input]) -> None:
        expected = {name for name, fact in self.graph.facts.items() if fact.kind == INPUT}
        if set(inputs) != expected:
            absent = ", ".join(sorted(expected - set(inputs))) or "none"
            extra = ", ".join(sorted(set(inputs) - expected)) or "none"
            raise ValueError(f"inputs differ from the graph: missing {absent}; unknown {extra}")
