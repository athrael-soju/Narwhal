"""What a stage's action receives: its instance, inputs, records and the run's controls."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..run_record import (
    key,
)

if TYPE_CHECKING:
    from .run import Run


class StageContext:
    """What a stage action sees: its instance, its attempt directory and the upstream results.

    A new attempt deletes the Jobs in `stale_jobs` and confirms each with `jobs_deleted`.
    """

    def __init__(
        self,
        run: Run,
        stage: str,
        instance: str,
        attempt: int,
        directory: Path,
        previous: Mapping[str, Any] | None,
    ) -> None:
        self._run = run
        self.stage = stage
        self.instance = instance
        self.attempt = attempt
        self.directory = directory
        self.run_directory = run.directory
        self.run_id: str = run.record["run_id"]
        self.previous = previous

    @property
    def resumed(self) -> bool:
        """Whether this attempt resumes an interrupted one whose work its action adopted."""
        return self.previous is not None and self.previous["attempt"] == self.attempt

    @property
    def cancelled(self) -> bool:
        """Whether the pass's `Stop` cancelled this stage; the action then raises `Cancelled`."""
        stop = self._run.stop
        return stop is not None and stop.cancelled(self.stage)

    def record_jobs(self, names: Sequence[str]) -> None:
        """Record the Jobs this attempt is about to create, before it creates any of them."""
        self._run.records.record_jobs(key(self.stage, self.instance), names)

    def record_job_uid(self, name: str, uid: str) -> None:
        """Record the uid of a Job this attempt created, once the API returns it."""
        self._run.records.record_job_uid(key(self.stage, self.instance), name, uid)

    @property
    def job_uids(self) -> dict[str, str]:
        """The uid of each Job this attempt recorded creating."""
        return dict(self._run.record["stages"][key(self.stage, self.instance)]["job_uids"])

    @property
    def stale_jobs(self) -> tuple[str, ...]:
        """Jobs of earlier attempts that no attempt has confirmed deleted yet."""
        return tuple(self._run.record["stages"][key(self.stage, self.instance)]["stale_jobs"])

    def jobs_deleted(self, names: Sequence[str]) -> None:
        """Drop Jobs from `stale_jobs` once they are deleted, or found already gone."""
        self._run.records.jobs_deleted(key(self.stage, self.instance), names)

    def sibling(self, instance: str) -> Mapping[str, Any] | None:
        """Return this stage's record for another of its instances, or None when it has none.

        A concurrent stage reads no sibling.
        """
        return self._run.record["stages"].get(key(self.stage, instance))

    def forget(self, stage: str, instance: str = "") -> None:
        """Drop the record of a stage instance that the stage no longer runs for."""
        self._run.records.forget(stage, instance)

    def product(self, fact: str, instance: str = "") -> Any:
        """Return the current value of a fact that a stage before this one produced."""
        producer = self._run.graph.producer(fact)
        if producer not in self._run.graph.upstream(self.stage):
            raise ValueError(f"{self.stage} does not run after {producer}, which produces {fact}")
        return self._run.values[key(fact, instance)]

    def outputs(self, stage: str, instance: str = "") -> Path:
        """Return the attempt directory of a passed stage before this one."""
        if stage not in self._run.graph.upstream(self.stage):
            raise ValueError(f"{self.stage} does not run after {stage}")
        return self._run.directory / self._run.record["stages"][key(stage, instance)]["directory"]
