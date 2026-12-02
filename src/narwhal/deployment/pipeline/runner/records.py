"""The run record's stage entries: attempts, ends, passes and the Jobs each attempt made."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import run_record, stages
from ..commands import RemoteTimeout
from ..graph import LIVE, Stage
from ..run_record import (
    CANCELLED,
    FAILED,
    INTERRUPTED,
    PASSED,
    RUNNING,
    TIMEOUT,
    key,
)
from . import contract
from . import run as run_module
from .context import StageContext
from .contract import Cancelled, Interrupted, Outcome, RunCancelled, Spent, StageFailed

if TYPE_CHECKING:
    from .run import Run


class Records:
    """The run record's stage entries: attempts, ends, passes and the Jobs each attempt made."""

    def __init__(self, run: Run) -> None:
        self.run = run

    def attempt(
        self,
        spec: Stage,
        instance: str,
        previous: Mapping[str, Any] | None,
        reasons: Sequence[str],
        *,
        resume: bool = False,
    ) -> None:
        """Record a new attempt of `instance` of `spec`, run it and record how it ended."""
        name = key(spec.name, instance)
        entry = self.entry(spec, instance, previous, reasons, resume=resume)
        attempt = entry["attempt"]
        relative = Path(entry["directory"])
        directory = self.run.directory / relative
        try:
            # The record names the attempt before its directory exists, so a crash is recoverable.
            with self.run.writing():
                self.run.record["stages"][name] = entry
                run_record.write(self.run.directory, self.run.record)
            directory.parent.mkdir(parents=True, exist_ok=True)
            directory.mkdir(mode=0o700, exist_ok=resume)
            context = StageContext(self.run, spec.name, instance, attempt, directory, previous)
            outputs, live, products = self.returned(
                spec, context, entry, lambda processes: entry.update(processes=processes)
            )
        except BaseException as error:
            raised = self.ended(spec, entry, error)
            if raised is error:
                raise
            raise raised from error
        self.passed_entry(spec, instance, previous, entry, outputs, live, products)

    def returned(
        self,
        spec: Stage,
        context: StageContext,
        entry: dict[str, Any],
        keep: Callable[[list[dict[str, Any]]], None],
    ) -> tuple[list[dict[str, Any]], set[Path], dict[str, Any]]:
        """Run an attempt's action; return its outputs, live outputs and products."""
        self.run.runner.observer.started(spec.name, context.instance, context.attempt)
        outcome = (
            self.run.execute_action(self.run.runner.actions[spec.name], context, entry) or Outcome()
        )
        self.run.runner.observer.passed(spec.name, context.instance)
        keep(json.loads(json.dumps([dict(p) for p in outcome.processes])))
        if set(outcome.products) != set(spec.produces):
            raise ValueError(
                f"{spec.name} must return products {', '.join(spec.produces) or 'none'}"
            )
        products = json.loads(json.dumps(dict(outcome.products)))
        live = self.run.live_paths(context.directory, outcome.live)
        outputs = self.run.outputs(context.directory, live)
        return outputs, live, products

    def ended(
        self,
        spec: Stage,
        entry: dict[str, Any],
        error: BaseException,
        interrupted: str | None = None,
    ) -> BaseException:
        """Record how an attempt ended with `error`; return what the pass raises for it.

        `interrupted` says why the main thread interrupted a concurrent attempt.
        """
        name = key(spec.name, entry["instance"])
        if interrupted == run_module.SIGNAL or (
            interrupted is None and isinstance(error, KeyboardInterrupt)
        ):
            self.run.finish(spec, entry, CANCELLED, error)
            return RunCancelled(name, entry)
        if interrupted == run_module.STOP:
            self.run.finish(spec, entry, CANCELLED, error)
            return contract.Stopped()
        if isinstance(error, (stages.StageTimeout, RemoteTimeout)):
            self.run.finish(spec, entry, TIMEOUT, error)
            return StageFailed(name, entry)
        if isinstance(error, Spent):
            self.run.finish(spec, entry, FAILED, error)
            self.run.spend(error)
            return contract.Restart(key(error.fact, error.instance))
        if isinstance(error, Interrupted):
            self.run.finish(spec, entry, INTERRUPTED, error)
            return StageFailed(name, entry)
        stopped = self.run.stop is not None and self.run.stop.cancelled(spec.name)
        if isinstance(error, Cancelled) and stopped:
            self.run.finish(spec, entry, CANCELLED, error)
            return contract.Stopped()
        # Only the pass's Stop cancels a stage; any other `Cancelled` is the action's failure.
        self.run.finish(spec, entry, FAILED, error)
        if isinstance(error, Exception):
            return StageFailed(name, entry)
        return error

    def entry(
        self,
        spec: Stage,
        instance: str,
        previous: Mapping[str, Any] | None,
        reasons: Sequence[str],
        *,
        resume: bool = False,
    ) -> dict[str, Any]:
        """Return the record of a new or resumed attempt as it starts."""
        attempt = 1 if previous is None else previous["attempt"] + (0 if resume else 1)
        parts = (spec.name, instance) if instance else (spec.name,)
        relative = Path("stages", *parts, f"attempt-{attempt}")
        return {
            "stage": spec.name,
            "scope": spec.scope,
            "instance": instance,
            "status": RUNNING,
            "attempt": attempt,
            "directory": str(relative),
            "definition": self.run.graph.definition(spec.name),
            "input_digests": self.run.freshness.digests(spec, instance, starting=True),
            "outputs": [],
            "live_outputs": [],
            # Until this attempt returns, the record keeps the earlier attempt's products.
            "products": dict(previous["products"]) if previous else {},
            "processes": list(previous["processes"]) if previous else [],
            "command": None,
            "started_at": previous["started_at"] if resume and previous else time.time(),
            "ended_at": None,
            "failure": None,
            "invalidation": None,
            "jobs": list(previous["jobs"]) if resume and previous else [],
            "job_uids": dict(previous["job_uids"]) if resume and previous else {},
            "stale_jobs": (
                []
                if previous is None
                else list(previous["stale_jobs"])
                if resume
                else list(dict.fromkeys([*previous["stale_jobs"], *previous["jobs"]]))
            ),
            "reasons": list(previous["reasons"]) if resume and previous else list(reasons),
            "observed_at": {},
            "reused": None,
        }

    def passed_entry(
        self,
        spec: Stage,
        instance: str,
        previous: Mapping[str, Any] | None,
        entry: dict[str, Any],
        outputs: list[dict[str, Any]],
        live: AbstractSet[Path],
        products: Mapping[str, Any],
        reused: Mapping[str, Any] | None = None,
    ) -> None:
        """Record a passed attempt with its outputs and products."""
        for fact, value in products.items():
            self.run.values[key(fact, instance)] = value
        with self.run.writing():
            entry.update(
                status=PASSED,
                outputs=outputs,
                live_outputs=sorted(
                    os.path.relpath(path, os.path.abspath(self.run.directory)) for path in live
                ),
                products=dict(products),
                input_digests=self.run.freshness.digests(spec, instance),
                observed_at={
                    fact: self.run.runner.clock()
                    for fact in spec.produces
                    if self.run.graph.facts[fact].kind == LIVE
                },
                ended_at=time.time(),
                reused=dict(reused) if reused is not None else None,
            )
            if previous is not None:
                self.run.freshness.invalidate_others(spec, instance, previous)
            run_record.write(self.run.directory, self.run.record)
        self.run.passed.add(key(spec.name, instance))

    def forget(self, stage: str, instance: str) -> None:
        """Drop the record entry of `stage` for `instance`, which the stage no longer runs for."""
        if instance in self.run.instances_of(self.run.graph.stages[stage]):
            raise ValueError(f"{key(stage, instance)} still runs, so its record stays")
        with self.run.writing():
            if self.run.record["stages"].pop(key(stage, instance), None) is not None:
                run_record.write(self.run.directory, self.run.record)

    def record_jobs(self, name: str, jobs: Sequence[str]) -> None:
        """Add Job names to a running attempt's record, and write it before any is created."""
        entry = self.run.record["stages"][name]
        if entry["status"] != RUNNING:
            raise ValueError(f"{name} is not running, so it creates no Job")
        added = [job for job in dict.fromkeys(jobs) if job not in entry["jobs"]]
        if invalid := [job for job in added if not run_record.JOB.fullmatch(job)]:
            raise ValueError(f"{name}: Job names must be DNS-1123 labels: {', '.join(invalid)}")
        if not added:
            return
        with self.run.writing():
            entry["jobs"].extend(added)
            run_record.write(self.run.directory, self.run.record)

    def record_job_uid(self, name: str, job: str, uid: str) -> None:
        """Record the uid of a Job a running attempt named and created, and write the record."""
        entry = self.run.record["stages"][name]
        if entry["status"] != RUNNING:
            raise ValueError(f"{name} is not running, so it creates no Job")
        if job not in entry["jobs"]:
            raise ValueError(f"{name}: Job {job} is not one this attempt recorded")
        if entry["job_uids"].get(job) == uid:
            return
        with self.run.writing():
            entry["job_uids"][job] = uid
            run_record.write(self.run.directory, self.run.record)

    def jobs_deleted(self, name: str, jobs: Sequence[str]) -> None:
        """Drop deleted Jobs from a running attempt's `stale_jobs`, and write the record."""
        entry = self.run.record["stages"][name]
        if entry["status"] != RUNNING:
            raise ValueError(f"{name} is not running, so it deletes no Job")
        if unknown := sorted(set(jobs) - set(entry["stale_jobs"])):
            raise ValueError(f"{name}: {', '.join(unknown)} are not stale Jobs of this stage")
        if not jobs:
            return
        with self.run.writing():
            entry["stale_jobs"] = [job for job in entry["stale_jobs"] if job not in set(jobs)]
            run_record.write(self.run.directory, self.run.record)
