"""Reuse of an earlier run's passed stages, checked against host fingerprints and evidence."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from narwhal.contracts import canonical_digest

from ...provision import reuse
from ...provision.reuse import Check as ReuseCheck
from .. import run_record
from ..graph import INPUT, Stage
from ..run_record import (
    CANCELLED,
    FAILED,
    PASSED,
    key,
)
from .context import StageContext
from .contract import (
    RunCancelled,
    StageFailed,
)

if TYPE_CHECKING:
    from .run import Run


def _fields(ours: Any, theirs: Any) -> str:
    """Return the fields two fingerprints differ in, as a suffix of their mismatch."""
    if not isinstance(ours, Mapping) or not isinstance(theirs, Mapping):
        return ""
    fields = [
        name
        for name in sorted(set(ours) | set(theirs))
        if canonical_digest(ours.get(name)) != canonical_digest(theirs.get(name))
    ]
    return f" in {', '.join(fields)}" if fields else ""


class Reuse:
    """Reuse of an earlier run's passed stages, checked against host fingerprints and evidence."""

    def __init__(self, run: Run) -> None:
        self.run = run

    def reuse_check(
        self, spec: Stage, instance: str
    ) -> tuple[ReuseCheck | None, tuple[Mapping[str, Any], tuple[reuse.Evidence, ...]] | None]:
        """Compare a reusable stage instance with the source's record of it.

        Inputs compare under the source's salt; the rest compare by value.
        """
        source = self.run.source
        if source is None or not spec.reusable:
            return None, None
        name = key(spec.name, instance)
        entry = source.entry(name)
        if entry is None:
            problem = f"run {source.run_id} has no {name}"
        elif entry["status"] != PASSED:
            problem = f"{name} is {entry['status']} in run {source.run_id}"
        elif entry["definition"] != self.run.graph.definition(spec.name):
            problem = "the stage definition differs"
        elif set(entry["products"]) != set(spec.produces) or entry["processes"]:
            problem = f"{name} recorded other products or processes in run {source.run_id}"
        else:
            problem = ""
        if entry is None or problem:
            return ReuseCheck(source.run_id, str(source.directory), (problem,)), None
        mismatches: list[str] = []
        matched: dict[str, str] = {}
        recorded = entry["input_digests"]
        saved, self.run.unknown = self.run.unknown, []
        try:
            current = self.run.freshness.digests(spec, instance)
            pending = list(self.run.unknown)
            skipped = set(pending)
        except (ValueError, KeyError, OSError):
            if not self.run.dry:
                raise
            facts = {fact.name: fact for fact, _ in self.run.graph.reruns_of(spec.name)}
            current = {
                name: self.run.keyed_digest(self.run.inputs[name].digest)
                for name, fact in facts.items()
                if fact.kind == INPUT
            }
            producers = {self.run.graph.producer(name) for name in facts if name not in current}
            waiting = [stage for stage in self.run.pending if stage in producers]
            pending = [f"what {', '.join(waiting) or 'earlier stages'} produce"]
            skipped = {name for name in recorded if name.partition("[")[0] not in current}
        finally:
            self.run.unknown = saved
        # An input that names the run, such as a fleet's uid, differs between any two runs.
        per_run = {name for name in set(current) | set(recorded) if self._per_run(name)}
        for fact_key in sorted((set(current) | set(recorded)) - skipped - per_run):
            if fact_key not in current:
                mismatches.append(f"{fact_key} is only in run {source.run_id}")
            elif fact_key not in recorded:
                mismatches.append(f"{fact_key} is not in run {source.run_id}")
            else:
                fact = self.run.graph.facts[fact_key.partition("[")[0]]
                theirs = (
                    run_record.keyed(source.salt, self.run.inputs[fact.name].digest)
                    if fact.kind == INPUT
                    else current[fact_key]
                )
                if theirs == recorded[fact_key]:
                    matched[fact_key] = current[fact_key]
                else:
                    mismatches.append(f"{fact_key} differs")
        self._compare_prints(mismatches, pending, matched)
        files: tuple[reuse.Evidence, ...] = ()
        try:
            files = source.evidence(entry)
        except reuse.Unverified as error:
            mismatches.append(f"run {source.run_id}: {error}")
        check = ReuseCheck(
            source.run_id, str(source.directory), tuple(mismatches), tuple(pending), matched
        )
        return check, ((entry, files) if check.reusable else None)

    def _per_run(self, fact_key: str) -> bool:
        fact = self.run.graph.facts.get(fact_key.partition("[")[0])
        return fact is not None and fact.per_run

    def _compare_prints(
        self, mismatches: list[str], pending: list[str], matched: dict[str, str]
    ) -> None:
        """Compare this run's host fingerprints with the source's."""
        fingerprint = self.run.runner.fingerprint
        source = self.run.source
        if fingerprint is None or source is None:
            return
        if self.run.source_prints is None:
            try:
                self.run.source_prints = dict(fingerprint(source.read))
            except Exception as error:
                self.run.source_prints = f"the host fingerprints of run {source.run_id}: {error}"
        theirs = self.run.source_prints
        if isinstance(theirs, str):
            mismatches.append(theirs)
            return
        try:
            ours = dict(fingerprint(self._read))
        except reuse.Undecided as undecided:
            pending.append(f"the host fingerprints, which {undecided} records")
            return
        except Exception as error:
            mismatches.append(f"the host fingerprints of this run: {error}")
            return
        for name in sorted(set(ours) | set(theirs)):
            if name not in ours:
                mismatches.append(f"{name} is only in run {source.run_id}")
            elif name not in theirs:
                mismatches.append(f"{name} is not in run {source.run_id}")
            elif canonical_digest(ours[name]) != canonical_digest(theirs[name]):
                mismatches.append(f"{name} differs{_fields(ours[name], theirs[name])}")
            else:
                matched[name] = self.run.keyed_digest(canonical_digest(ours[name]))

    def _read(self, name: str, path: str) -> bytes:
        """Return a verified file of a passed stage instance in this pass (see `reuse.Read`)."""
        entry = self.run.record["stages"].get(name)
        stage = name.partition("[")[0]
        if (
            entry is None
            or entry["status"] != PASSED
            or (self.run.dry and stage in self.run.pending)
        ):
            raise reuse.Undecided(name)
        return reuse.read_output(self.run.directory, self.run.salt, entry, path)

    def reuse_passed(
        self,
        spec: Stage,
        instance: str,
        previous: Mapping[str, Any] | None,
        reasons: Sequence[str],
        check: ReuseCheck,
        evidence: tuple[Mapping[str, Any], tuple[reuse.Evidence, ...]],
    ) -> None:
        """Record a new attempt that copies the source's verified evidence instead of running.

        A copy that ends part way records no Job, so the next pass copies again into a new attempt.
        """
        name = key(spec.name, instance)
        source, files = evidence
        entry = self.run.records.entry(spec, instance, previous, reasons)
        directory = self.run.directory / entry["directory"]
        try:
            with self.run.writing():
                self.run.record["stages"][name] = entry
                run_record.write(self.run.directory, self.run.record)
            reuse.write(directory, files)
            if self.run.runner.place is not None:
                attempt = entry["attempt"]
                context = StageContext(self.run, spec.name, instance, attempt, directory, previous)
                self.run.runner.place(context, files)
            outputs = self.run.outputs(directory)
        except KeyboardInterrupt as error:
            self.run.finish(spec, entry, CANCELLED, error)
            raise RunCancelled(name, entry) from error
        except Exception as error:
            self.run.finish(spec, entry, FAILED, error)
            raise StageFailed(name, entry) from error
        earlier = source["reused"]
        reused = {
            "run_id": check.run_id,
            "run": check.run,
            "attempt": source["attempt"],
            "measured_at": earlier["measured_at"] if earlier else source["ended_at"],
            "digests": dict(check.digests),
        }
        products = json.loads(json.dumps(source["products"]))
        self.run.records.passed_entry(
            spec, instance, previous, entry, outputs, frozenset(), products, reused
        )
