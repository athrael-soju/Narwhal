"""The runner's contract types: inputs, outcomes, stops, observers, topologies and results."""

from __future__ import annotations

import os
import stat
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from narwhal.contracts import canonical_digest
from narwhal.files import regular_file_digest

from ...launch_engine.evidence import CheckFailed
from ...provision.reuse import Check as ReuseCheck
from .. import run_record
from ..graph import Stage
from ..run_record import (
    TIMEOUT,
    key,
)

if TYPE_CHECKING:
    from .context import StageContext


@dataclass(frozen=True)
class Input:
    """One run input: its digest and where the value came from. Secrets enter only as digests."""

    digest: str
    source: str

    @classmethod
    def value(cls, value: Any, source: str) -> Input:
        """Return the input of `value`, by its canonical digest."""
        return cls(canonical_digest(value), source)

    @classmethod
    def file(cls, path: Path) -> Input:
        """Return the input of the regular file `path`, by its digest."""
        return cls("sha256:" + regular_file_digest(path), str(path))


@dataclass(frozen=True)
class Outcome:
    """What a passed stage returns: one value per fact it produces, and the processes it started.

    `live` names files that the processes keep writing; their growth never reruns the stage.
    """

    products: Mapping[str, Any] = field(default_factory=dict)
    processes: tuple[Mapping[str, Any], ...] = ()
    live: tuple[Path, ...] = ()


@dataclass(frozen=True)
class Command:
    """A stage that runs one command under `stages.run` in its attempt directory.

    Credentials belong in `env`, because the run record keeps `argv`.
    """

    argv: Callable[[StageContext], Sequence[str]]
    env: Callable[[StageContext], Mapping[str, str]] | None = None
    timeout: float | None = None
    default_timeout: float = 300
    outcome: Callable[[StageContext], Outcome] | None = None


@dataclass(frozen=True)
class Refreshed:
    """What a probe returns for a supervised process that restarted and passed its check again.

    `checked=False` marks a restart the probe did not check; `run` and `inspect` treat it as gone.
    """

    value: Any
    checked: bool = True


@dataclass(frozen=True)
class Unobserved:
    """What a probe returns when observing its fact would change the target.

    `run` and `inspect` never take it as holding.
    """

    value: Any


@dataclass(frozen=True)
class Held:
    """What a probe returns when its fact cannot be observed but nothing says it changed.

    Every pass keeps the recorded value and does not count it as an observation.
    """

    value: Any


@dataclass(frozen=True)
class Adoptable:
    """A stage action whose interrupted attempt can resume, adopting the work it started.

    `adopt(previous)` returns whether the work the interrupted attempt recorded still exists.
    """

    action: Callable[[StageContext], Outcome | None]
    adopt: Callable[[Mapping[str, Any]], bool]

    def __call__(self, context: StageContext) -> Outcome | None:
        return self.action(context)


class Stop:
    """Ends one pass early, from another thread.

    `request()` ends the pass at the next instance boundary; `cancel(stage, ...)` also stops stages.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requested = False
        self._cancelled: set[str] = set()

    def request(self) -> None:
        """Ask the run to stop at the next boundary between stage instances."""
        with self._lock:
            self._requested = True

    def cancel(self, *names: str) -> None:
        """Cancel the stages `names` and ask the run to stop."""
        with self._lock:
            self._cancelled.update(names)
            self._requested = True

    @property
    def requested(self) -> bool:
        """Return whether a stop was asked for."""
        with self._lock:
            return self._requested

    def cancelled(self, stage: str) -> bool:
        """Return whether `stage` was cancelled."""
        with self._lock:
            return stage in self._cancelled


class Cancelled(Exception):
    """What an action raises once its stage was cancelled and it has removed what it started."""


class Interrupted(Exception):
    """What an action raises when it loses sight of work that may still run.

    The next pass asks the action to adopt that work.
    """


def check_source(directory: Path, run: Path) -> None:
    """Refuse an earlier run directory to reuse that is `run` itself or no run directory."""
    if directory.resolve() == run.resolve():
        raise ValueError(f"{directory} is the run directory itself, not an earlier run")
    if not directory.is_dir():
        raise ValueError(f"{directory} is not a run directory to reuse")
    check_directory(directory)


def check_directory(directory: Path) -> None:
    """Refuse a run directory that another user owns or may write, or a record that is no file."""
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError(f"{directory} must be a directory this user owns")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError(
            f"{directory} has mode {stat.S_IMODE(info.st_mode):04o}, which lets other "
            "users in; run chmod 700 on it"
        )
    record = directory / run_record.RECORD
    if record.exists() or record.is_symlink():
        found = record.lstat()
        if not stat.S_ISREG(found.st_mode) or found.st_uid != os.getuid():
            raise ValueError(f"{record} must be a regular file this user owns")


Action = Callable[["StageContext"], "Outcome | None"] | Command


# A probe returns the current value, `Refreshed`, or None when the process or route is gone.
Probe = Callable[[str, Any], Any]


@dataclass(frozen=True)
class LiveCheck:
    """What `Runner.inspect` found for one live fact a passed stage recorded."""

    key: str
    stage: str
    state: str
    detail: str = ""


class Topology(Protocol):
    """The instances of each scope, their capabilities and the named relations between them.

    A topology may define `known(scope) -> bool`, true when the run's inputs decide the instances.
    """

    def instances(self, scope: str) -> Sequence[str]:
        """Return the instances of `scope`."""

    def capable(self, capability: str, instance: str) -> bool:
        """Return whether `instance` has `capability`."""

    def related(self, relation: str, instance: str) -> Sequence[str]:
        """Return the instances `relation` ties to `instance`."""


@dataclass(frozen=True)
class StaticTopology:
    """A topology known before the run starts."""

    scopes: Mapping[str, Sequence[str]]
    relations: Mapping[str, Mapping[str, Sequence[str]]] = field(default_factory=dict)
    capabilities: Mapping[str, Sequence[str]] = field(default_factory=dict)

    def instances(self, scope: str) -> Sequence[str]:
        """Return the instances of `scope`."""
        if scope not in self.scopes:
            raise ValueError(f"topology has no instances for scope {scope}")
        return tuple(self.scopes[scope])

    def known(self, scope: str) -> bool:
        """Return True: a static topology knows every scope."""
        return True

    def capable(self, capability: str, instance: str) -> bool:
        """Return whether `instance` has `capability`."""
        if capability not in self.capabilities:
            raise ValueError(f"topology does not describe capability {capability}")
        return instance in self.capabilities[capability]

    def related(self, relation: str, instance: str) -> Sequence[str]:
        """Return the instances `relation` ties to `instance`."""
        if instance not in self.relations.get(relation, {}):
            raise ValueError(f"topology relation {relation} has no entry for {instance}")
        return tuple(self.relations[relation][instance])


@dataclass(frozen=True)
class Decision:
    """Whether one stage instance ran, and why.

    `ran` is false and `reuse.reusable` true for a stage whose evidence was copied.
    """

    key: str
    ran: bool
    reasons: tuple[str, ...]
    unobserved: tuple[str, ...] = ()
    reuse: ReuseCheck | None = None


def copied(decision: Decision) -> bool:
    """Whether the decision copied an earlier run's evidence for its stage."""
    return decision.reuse is not None and decision.reuse.reusable


class Observer:
    """What a pass reports as it goes. Each method does nothing unless a subclass says so."""

    def begin(
        self,
        stages: Sequence[Stage],
        record: Mapping[str, Any],
        instances: Mapping[str, Sequence[str]],
    ) -> None:
        """Hear that the pass starts, with the stages it runs up to and the record it found."""

    def stage(self, name: str, instances: Sequence[str]) -> None:
        """Hear that the pass reached a stage, which runs for these instances."""

    def decided(self, decision: Decision) -> None:
        """One stage instance holds, runs or copies an earlier run's evidence."""

    def started(self, stage: str, instance: str, attempt: int) -> None:
        """Hear that an attempt's action starts."""

    def passed(self, stage: str, instance: str) -> None:
        """Hear that an attempt's action returned."""

    def ended(self, stage: str, instance: str, status: str) -> None:
        """Hear that an attempt ended failed, cancelled or otherwise not passed."""


@dataclass(frozen=True)
class RunResult:
    """What a run or plan did: its ID, decisions, stale lock and notes."""

    run_id: str
    decisions: tuple[Decision, ...]
    stale_lock: Mapping[str, Any] | None
    notes: tuple[str, ...] = ()
    stopped: bool = False


class StageFailed(RuntimeError):
    """A stage failed or timed out. `record` is its stage record with the failure and recovery.

    `others` names the other concurrent instances that failed while this one ran.
    """

    def __init__(self, key: str, record: Mapping[str, Any]) -> None:
        self.key = key
        self.record = record
        self.stale_lock: Mapping[str, Any] | None = None
        self.others: tuple[str, ...] = ()
        failure = record["failure"]
        detail = f"{failure['message']}; see {failure['recovery']}"
        super().__init__(f"{key} {record['status']}: {detail}")


def stage_result(
    entry: Mapping[str, Any], cause: BaseException | None = None
) -> tuple[str, str, int]:
    """Return the command result status, error code and exit code of a failed stage's record.

    The stage is a failed gate when `cause`, the error that failed it in this process, is a
    rejected check, when its host command exited 1, or when a fabric sample fell below a role's
    budget, whose failure records the required rate.
    """
    if entry["status"] == TIMEOUT:
        return "error", "stage_timeout", 4
    context = (entry.get("failure") or {}).get("context") or {}
    if (
        isinstance(cause, CheckFailed)
        or context.get("exit_status") == 1
        or "required_gbps" in context
    ):
        return "failed_gate", "gate_failed", 1
    return "error", "operation_failed", 4


class RunCancelled(KeyboardInterrupt):
    """SIGINT or SIGTERM ended the run during a stage, after its cleanup."""

    def __init__(self, key: str, record: Mapping[str, Any]) -> None:
        self.key = key
        self.record = record
        self.stale_lock: Mapping[str, Any] | None = None
        super().__init__(f"{key} cancelled; inspect {record['directory']}")


class Spent(RuntimeError):
    """An action found that an earlier stage's live product it needs is used up.

    The runner invalidates the producer and decides the graph again, once per fact instance.
    """

    def __init__(self, fact: str, instance: str, reason: str) -> None:
        self.fact = fact
        self.instance = instance
        super().__init__(f"{key(fact, instance)} is spent: {reason}")


class Restart(Exception):
    """Decide the graph again, after `Spent` facts invalidated their producers."""

    def __init__(self, *facts: str) -> None:
        self.facts = facts
        super().__init__(", ".join(facts))


class Stopped(Exception):
    """End the pass, after a `Stop` asked for it."""


class HelpersSurvived(RuntimeError):
    """Helpers of a stage an earlier runner left running survived their cleanup."""

    def __init__(self, key: str, survivors: Mapping[str, Any], holder: str) -> None:
        self.key = key
        self.survivors = survivors
        self.stale_lock: Mapping[str, Any] | None = None
        super().__init__(
            f"{key}: helper processes {dict(survivors)} of {holder} survived cleanup; "
            "stop them and run again"
        )
