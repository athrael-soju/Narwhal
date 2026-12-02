"""Run a stage graph in a run directory, skipping each stage whose recorded result holds."""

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

# `place(context, files)` writes a reused attempt's files where later stages read them.
Place = Callable[[StageContext, Sequence[reuse.Evidence]], None]


class Runner:
    """Runs one stage graph for one target in one run directory."""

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
        """Set up a pass over `graph` in `directory`.

        `max_age` is how many seconds an observation of a live fact holds, by fact.
        """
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
        """Run every stage up to and including `until`, or the whole graph.

        `reuse_from` names an earlier run directory whose evidence a reusable stage copies.
        """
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
        """Decide every stage up to `until` as `run` would, without running or recording one."""
        order = self._order(until)
        self._check_inputs(inputs)
        source = self._source(reuse_from)
        return run.Run(self, inputs, until, order, dry=True, source=source).execute()

    def _source(self, directory: Path | None) -> reuse.Source | None:
        """Return the earlier run `reuse_from` names, checked as `status` checks a run directory."""
        if directory is None:
            return None
        check_source(directory, self.directory)
        return reuse.Source(directory, self.target)

    def inspect(
        self, *, refresh: bool, watcher: Any = None
    ) -> tuple[dict[str, Any], tuple[LiveCheck, ...]]:
        """Check the live facts of every passed stage, and return the record and what was found.

        With `refresh`, a restarted process that passed its check replaces its recorded identity.
        """
        if not (self.directory / run_record.RECORD).exists():
            raise ValueError(f"{self.directory} holds no run record; run narwhal deploy run")
        check_directory(self.directory)
        guard = run_record.locked(self.directory) if refresh else contextlib.nullcontext()
        with guard:
            record = run_record.read(self.directory)
            checks = []
            changed = False
            rank = {name: index for index, name in enumerate(self.graph.order())}
            ordered = dict(
                sorted(
                    record["stages"].items(),
                    key=lambda item: rank.get(item[1]["stage"], len(rank)),
                )
            )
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
                            ),
                        ),
                    )
                    for _, entry, fact, together in live
                ]
            )
            present: dict[str, set[str] | None] = {}

            def left(entry: Mapping[str, Any]) -> bool:
                """Return whether the topology no longer has the entry's instance."""
                scope = self.graph.stages[entry["stage"]].scope
                if not entry["instance"]:
                    return False
                if scope not in present:
                    try:
                        present[scope] = set(self.topology.instances(scope))
                    except (ValueError, OSError, LookupError):
                        present[scope] = None
                found = present[scope]
                return found is not None and entry["instance"] not in found

            for (name, entry, fact, _), (found, current) in zip(live, observed, strict=True):
                fact_key = key(fact, entry["instance"])
                # An instance that left the fleet may be gone, and its host out of reach.
                if (not found or current is None) and left(entry):
                    continue
                if not found:
                    checks.append(LiveCheck(fact_key, name, "unreadable", str(current)))
                    continue
                if isinstance(current, Unobserved):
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
        """Make each live check, and return `(True, value)` or `(False, error)` in order."""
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
