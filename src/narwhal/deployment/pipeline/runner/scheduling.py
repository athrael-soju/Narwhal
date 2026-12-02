"""Which stage instances run next, together or alone, and how their ends settle the run."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import run_record
from ..commands import Interruption, interruptible
from ..graph import LIVE, Stage
from ..run_record import (
    INTERRUPTED,
    key,
)
from . import contract
from . import run as run_module
from .context import StageContext
from .contract import Decision, RunCancelled, StageFailed

if TYPE_CHECKING:
    from .run import Run


# Seconds the main thread waits on a concurrent stage's threads before it looks at its `Stop`.
_POLL_SECONDS = 0.2


@dataclass(frozen=True)
class _Planned:
    """A stage instance that needs an attempt, as `Run.decide` decided it."""

    instance: str
    previous: Mapping[str, Any] | None
    reasons: Sequence[str]
    resume: bool
    decision: Decision


@dataclass(eq=False)
class _Task:
    """One attempt of a concurrent stage: what the main thread started and its thread handed back.

    Only the main thread changes the record.
    """

    spec: Stage
    instance: str
    previous: Mapping[str, Any] | None
    entry: dict[str, Any]
    slot: int
    context: StageContext | None = None
    future: Future[None] | None = None
    interruption: Interruption = field(default_factory=Interruption)
    interrupted: str | None = None
    processes: list[dict[str, Any]] | None = None
    returned: tuple[list[dict[str, Any]], set[Path], dict[str, Any]] | None = None
    error: BaseException | None = None
    settled: bool = False
    raises: BaseException | None = None

    @property
    def key(self) -> str:
        return key(self.spec.name, self.instance)

    def keep(self, processes: list[dict[str, Any]]) -> None:
        self.processes = processes


class Scheduler:
    """Which stage instances run next, together or alone, and how their ends settle the run."""

    def __init__(self, run: Run) -> None:
        self.run = run

    def decide(self, spec: Stage, instance: str, first: bool) -> _Planned | None:
        """Decide one stage instance and record the decision; return the attempt it needs."""
        name = key(spec.name, instance)
        previous = self.run.record["stages"].get(name)
        reasons = self.run.freshness.reasons(spec, instance, previous)
        resume = bool(reasons) and self._resumes(spec, instance, previous)
        if resume:
            assert previous is not None
            reasons = [f"resumes interrupted attempt {previous['attempt']}"]
        check, evidence = (None, None)
        if reasons and not resume:
            check, evidence = self.run.reuser.reuse_check(spec, instance)
        if check is not None and check.reusable and evidence is not None:
            self.run.decisions.append(Decision(name, False, tuple(reasons), (), check))
            self.run.reuser.reuse_passed(spec, instance, previous, reasons, check, evidence)
            self.run.runner.observer.decided(self.run.decisions[-1])
            return None
        if check is not None and check.mismatches:
            blocked = f"reuse of run {check.run_id} blocked: {', '.join(check.mismatches)}"
            reasons = [*reasons, blocked]
        decision = None
        if first or reasons:
            unobserved = () if reasons else tuple(self.run.unobserved.pop(name, ()))
            decision = Decision(name, bool(reasons), tuple(reasons), unobserved, check)
            self.run.decisions.append(decision)
            self.run.runner.observer.decided(decision)
        if not reasons:
            assert previous is not None
            for fact in spec.produces:
                if self.run.graph.facts[fact].kind != LIVE:
                    self.run.values[key(fact, instance)] = previous["products"][fact]
            return None
        assert decision is not None
        return _Planned(instance, previous, reasons, resume, decision)

    def together(self, spec: Stage, instances: Sequence[str], *, first: bool) -> None:
        """Run a concurrent stage's instances in up to `concurrency` threads."""
        self.run.boundary()
        self.run.prefetch(spec, instances)
        try:
            planned = [
                found for instance in instances if (found := self.decide(spec, instance, first))
            ]
        finally:
            self.run.probed.clear()
        if not planned:
            return
        tasks: list[_Task] = []
        limit = min(self.run.runner.concurrency, len(planned))
        with (
            run_module.Ordered(len(planned)) as output,
            ThreadPoolExecutor(limit, thread_name_prefix=f"narwhal-{spec.name}") as pool,
        ):
            try:
                self._dispatch(spec, planned, tasks, limit, pool, output)
            except BaseException as error:
                self._interrupt(tasks, output)
                cancelled = next(
                    (t.raises for t in tasks if isinstance(t.raises, RunCancelled)), None
                )
                if not isinstance(error, KeyboardInterrupt) or cancelled is None:
                    raise
                raise cancelled from error
        self._conclude(planned, tasks)

    def _dispatch(
        self,
        spec: Stage,
        planned: Sequence[_Planned],
        tasks: list[_Task],
        limit: int,
        pool: ThreadPoolExecutor,
        output: run_module.Ordered,
    ) -> None:
        """Start the planned attempts in turn, up to `limit` at once, and record each as it ends."""
        waiting = deque(planned)
        while True:
            if not any(t.error or t.raises for t in tasks) and not self._requested():
                free = limit - sum(not t.settled for t in tasks)
                batch = [waiting.popleft() for _ in range(min(free, len(waiting)))]
                for task in self._begin(spec, batch, tasks):
                    if task.error is None:
                        task.future = pool.submit(self._work, task, output)
            running = [t for t in tasks if not t.settled]
            if not running:
                return
            if self.run.stop is not None and self.run.stop.cancelled(spec.name):
                for task in running:
                    if task.interrupted is None:
                        task.interrupted = run_module.STOP
                        task.interruption.interrupt()
            futures = [t.future for t in running if t.future is not None]
            if len(futures) == len(running):
                wait(futures, timeout=_POLL_SECONDS, return_when=FIRST_COMPLETED)
            self._settle_ended(running, output)

    def _interrupt(self, tasks: Sequence[_Task], output: run_module.Ordered) -> None:
        """Interrupt every running attempt, as SIGINT interrupts the main thread's."""
        while True:
            running = [t for t in tasks if not t.settled]
            for task in running:
                task.interrupted = run_module.SIGNAL
                task.interruption.interrupt()
            try:
                while running:
                    futures = [t.future for t in running if t.future is not None]
                    if len(futures) == len(running):
                        wait(futures, timeout=_POLL_SECONDS)
                    self._settle_ended(running, output)
                    running = [t for t in running if not t.settled]
                return
            except KeyboardInterrupt:
                continue

    def _settle_ended(self, running: Sequence[_Task], output: run_module.Ordered) -> None:
        """Record each attempt whose thread has ended, in instance order."""
        with self.run.writing():
            for task in running:
                if task.future is None or task.future.done():
                    self._settle(task)
                    output.finished(task.slot)

    def _requested(self) -> bool:
        return self.run.stop is not None and self.run.stop.requested

    def _begin(self, spec: Stage, batch: Sequence[_Planned], tasks: list[_Task]) -> list[_Task]:
        """Add concurrent attempts to `tasks`, record them running and make their directories."""
        begun = []
        for planned in batch:
            entry = self.run.records.entry(
                spec, planned.instance, planned.previous, planned.reasons, resume=planned.resume
            )
            begun.append(_Task(spec, planned.instance, planned.previous, entry, len(tasks)))
            tasks.append(begun[-1])
        if not begun:
            return begun
        try:
            with self.run.writing():
                for task in begun:
                    self.run.record["stages"][task.key] = task.entry
                run_record.write(self.run.directory, self.run.record)
        except BaseException as error:
            for task in begun:
                task.error = error
            if not isinstance(error, Exception):
                raise
            return begun
        for task, planned in zip(begun, batch, strict=True):
            directory = self.run.directory / task.entry["directory"]
            try:
                directory.parent.mkdir(parents=True, exist_ok=True)
                directory.mkdir(mode=0o700, exist_ok=planned.resume)
                task.context = StageContext(
                    self.run,
                    spec.name,
                    task.instance,
                    task.entry["attempt"],
                    directory,
                    task.previous,
                )
            except BaseException as error:
                task.error = error
                if not isinstance(error, Exception):
                    raise
        return begun

    def _work(self, task: _Task, output: run_module.Ordered) -> None:
        """Run one attempt's action in this thread and keep what it returned for the main thread."""
        assert task.context is not None
        with output.writer(task.slot), interruptible(task.interruption):
            try:
                task.returned = self.run.records.returned(
                    task.spec, task.context, task.entry, task.keep
                )
            except BaseException as error:
                task.error = error

    def _settle(self, task: _Task) -> None:
        """Record a concurrent attempt that ended, as `_attempt` records one."""
        task.settled = True
        if task.processes is not None:
            task.entry["processes"] = task.processes
        if task.error is None and task.future is None:
            task.error = KeyboardInterrupt("interrupted before the action started")
        if task.error is None and task.future is not None and task.future.exception():
            task.error = task.future.exception()
        if task.error is None and task.returned is not None:
            outputs, live, products = task.returned
            spec, instance, entry = task.spec, task.instance, task.entry
            self.run.records.passed_entry(
                spec, instance, task.previous, entry, outputs, live, products
            )
            return
        error = task.error or RuntimeError(f"{task.key} returned nothing")
        task.error = error
        task.raises = self.run.records.ended(task.spec, task.entry, error, task.interrupted)

    def _conclude(self, planned: Sequence[_Planned], tasks: Sequence[_Task]) -> None:
        """End a concurrent stage after its attempts."""
        started = len(tasks)
        if started < len(planned):
            unstarted = {id(found.decision) for found in planned[started:]}
            self.run.decisions = [d for d in self.run.decisions if id(d) not in unstarted]
        failed = [task for task in tasks if task.raises is not None]
        if not failed:
            if started < len(planned):
                raise contract.Stopped
            return
        first = failed[0]
        assert first.raises is not None
        if isinstance(first.raises, contract.Restart):
            facts = [
                f for t in failed if isinstance(t.raises, contract.Restart) for f in t.raises.facts
            ]
            raise contract.Restart(*facts) from first.error
        if isinstance(first.raises, StageFailed):
            first.raises.others = tuple(task.key for task in failed[1:])
            if first.raises.others:
                first.raises.add_note(f"also failed: {', '.join(first.raises.others)}")
        if first.raises is first.error:
            raise first.raises
        raise first.raises from first.error

    def _resumes(self, spec: Stage, instance: str, previous: Mapping[str, Any] | None) -> bool:
        """Return whether an interrupted attempt resumes.

        An attempt that recorded no Job never resumes.
        """
        return (
            previous is not None
            and previous["status"] == INTERRUPTED
            and bool(previous["jobs"])
            and key(spec.name, instance) in self.run.adopted
            and previous["definition"] == self.run.graph.definition(spec.name)
            and previous["input_digests"]
            == self.run.freshness.digests(spec, instance, starting=True)
        )
