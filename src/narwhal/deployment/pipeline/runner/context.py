"""Context given to a stage action."""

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
    """View of the run given to the action of one stage instance."""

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
        """Whether this attempt resumes an interrupted attempt."""
        return self.previous is not None and self.previous["attempt"] == self.attempt

    @property
    def cancelled(self) -> bool:
        """Whether the stage was cancelled."""
        stop = self._run.stop
        return stop is not None and stop.cancelled(self.stage)

    def record_jobs(self, names: Sequence[str]) -> None:
        """Record the Kubernetes Jobs created by this attempt."""
        self._run.records.record_jobs(key(self.stage, self.instance), names)

    def record_job_uid(self, name: str, uid: str) -> None:
        """Record the uid of a Job created by this attempt."""
        self._run.records.record_job_uid(key(self.stage, self.instance), name, uid)

    @property
    def job_uids(self) -> dict[str, str]:
        """Recorded uid of each Job of this attempt."""
        return dict(self._run.record["stages"][key(self.stage, self.instance)]["job_uids"])

    @property
    def stale_jobs(self) -> tuple[str, ...]:
        """Jobs of earlier attempts that are not deleted yet."""
        return tuple(self._run.record["stages"][key(self.stage, self.instance)]["stale_jobs"])

    def jobs_deleted(self, names: Sequence[str]) -> None:
        """Remove deleted Jobs from the stale Jobs of the stage."""
        self._run.records.jobs_deleted(key(self.stage, self.instance), names)

    def sibling(self, instance: str) -> Mapping[str, Any] | None:
        """Record entry of another instance of the same stage."""
        return self._run.record["stages"].get(key(self.stage, instance))

    def forget(self, stage: str, instance: str = "") -> None:
        """Drop the record of a stage instance that left the fleet."""
        self._run.records.forget(stage, instance)

    def product(self, fact: str, instance: str = "") -> Any:
        """Value of a fact produced by an earlier stage."""
        producer = self._run.graph.producer(fact)
        if producer not in self._run.graph.upstream(self.stage):
            raise ValueError(f"{self.stage} does not run after {producer}, which produces {fact}")
        return self._run.values[key(fact, instance)]

    def outputs(self, stage: str, instance: str = "") -> Path:
        """Attempt directory of an earlier stage instance."""
        if stage not in self._run.graph.upstream(self.stage):
            raise ValueError(f"{self.stage} does not run after {stage}")
        return self._run.directory / self._run.record["stages"][key(stage, instance)]["directory"]
