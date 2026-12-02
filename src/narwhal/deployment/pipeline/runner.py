"""Run a stage graph in a run directory, skipping each stage whose recorded result holds."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import signal
import stat
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TextIO

from narwhal import __version__
from narwhal.contracts import canonical_digest
from narwhal.files import regular_file_digest

from ..launch_engine.evidence import CheckFailed
from ..launch_engine.runtime import SALT_BYTES
from ..provision import reuse
from ..provision.reuse import Check as ReuseCheck
from . import run_record, stages
from .commands import Interruption, RemoteTimeout, interruptible
from .graph import INPUT, LIVE, PRODUCT, Fact, Rerun, Stage, StageGraph
from .run_record import (
    CANCELLED,
    FAILED,
    INSTANCE,
    INTERRUPTED,
    INVALIDATED,
    PASSED,
    RUNNING,
    TARGETS,
    TIMEOUT,
    RunLocked,
    key,
)

__all__ = [
    "Adoptable",
    "Cancelled",
    "Command",
    "Decision",
    "Held",
    "HelpersSurvived",
    "Input",
    "Interrupted",
    "LiveCheck",
    "Outcome",
    "Refreshed",
    "RunCancelled",
    "RunLocked",
    "RunResult",
    "Runner",
    "Spent",
    "StageContext",
    "StageFailed",
    "StaticTopology",
    "Stop",
    "Topology",
    "Unobserved",
    "stage_result",
]

_TEMPORARY = re.compile(r"\." + re.escape(run_record.RECORD) + r"-[0-9a-f]{32}")
_GRAPH_CHANGES = "Deploy.md#rerunning-after-a-change"
# Seconds the main thread waits on a concurrent stage's threads before it looks at its `Stop`.
_POLL_SECONDS = 0.2
_SIGNAL = "signal"
_STOP = "stop"


@dataclass(frozen=True)
class Input:
    """One run input: its digest and where the value came from. Secrets enter only as digests."""

    digest: str
    source: str

    @classmethod
    def value(cls, value: Any, source: str) -> Input:
        return cls(canonical_digest(value), source)

    @classmethod
    def file(cls, path: Path) -> Input:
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
        with self._lock:
            self._requested = True

    def cancel(self, *names: str) -> None:
        with self._lock:
            self._cancelled.update(names)
            self._requested = True

    @property
    def requested(self) -> bool:
        with self._lock:
            return self._requested

    def cancelled(self, stage: str) -> bool:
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

    def instances(self, scope: str) -> Sequence[str]: ...

    def capable(self, capability: str, instance: str) -> bool: ...

    def related(self, relation: str, instance: str) -> Sequence[str]: ...


@dataclass(frozen=True)
class StaticTopology:
    """A topology known before the run starts."""

    scopes: Mapping[str, Sequence[str]]
    relations: Mapping[str, Mapping[str, Sequence[str]]] = field(default_factory=dict)
    capabilities: Mapping[str, Sequence[str]] = field(default_factory=dict)

    def instances(self, scope: str) -> Sequence[str]:
        if scope not in self.scopes:
            raise ValueError(f"topology has no instances for scope {scope}")
        return tuple(self.scopes[scope])

    def known(self, scope: str) -> bool:
        return True

    def capable(self, capability: str, instance: str) -> bool:
        if capability not in self.capabilities:
            raise ValueError(f"topology does not describe capability {capability}")
        return instance in self.capabilities[capability]

    def related(self, relation: str, instance: str) -> Sequence[str]:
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


def _copied(decision: Decision) -> bool:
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


class _Restart(Exception):
    """Decide the graph again, after `Spent` facts invalidated their producers."""

    def __init__(self, *facts: str) -> None:
        self.facts = facts
        super().__init__(", ".join(facts))


class _Stopped(Exception):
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


class StageContext:
    """What a stage action sees: its instance, its attempt directory and the upstream results.

    A new attempt deletes the Jobs in `stale_jobs` and confirms each with `jobs_deleted`.
    """

    def __init__(
        self,
        run: _Run,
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
        self._run.record_jobs(key(self.stage, self.instance), names)

    def record_job_uid(self, name: str, uid: str) -> None:
        """Record the uid of a Job this attempt created, once the API returns it."""
        self._run.record_job_uid(key(self.stage, self.instance), name, uid)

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
        self._run.jobs_deleted(key(self.stage, self.instance), names)

    def sibling(self, instance: str) -> Mapping[str, Any] | None:
        """Return this stage's record for another of its instances, or None when it has none.

        A concurrent stage reads no sibling.
        """
        return self._run.record["stages"].get(key(self.stage, instance))

    def forget(self, stage: str, instance: str = "") -> None:
        """Drop the record of a stage instance that the stage no longer runs for."""
        self._run.forget(stage, instance)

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
            return _Run(self, inputs, until, order, stop=stop, source=source).execute()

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
        return _Run(self, inputs, until, order, dry=True, source=source).execute()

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
                            _bound(self.probes[fact], entry["instance"], entry["products"][fact]),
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
                        _refresh(entry, fact_key, fact, current.value, self.clock())
                        changed = True
                elif canonical_digest(current) != canonical_digest(entry["products"][fact]):
                    checks.append(LiveCheck(fact_key, name, "changed"))
                else:
                    checks.append(LiveCheck(fact_key, name, "holds"))
            if changed:
                record["updated_at"] = time.time()
                with _held():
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
            results += _at_once(batch, self.concurrency)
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


def _refresh(entry: dict[str, Any], fact_key: str, fact: str, value: Any, observed: float) -> None:
    """Record a restarted process's checked identity in place of the identity its stage started."""
    value = json.loads(json.dumps(value))
    old = entry["products"][fact]
    entry["products"][fact] = value
    entry["observed_at"][fact] = observed
    if fact_key in entry["input_digests"]:
        entry["input_digests"][fact_key] = canonical_digest(value)
    if not isinstance(old, Mapping) or not isinstance(value, Mapping):
        return
    for index, process in enumerate(entry["processes"]):
        if {name: item for name, item in process.items() if name != "name"} == old:
            entry["processes"][index] = {"name": process["name"], **value}


@dataclass(frozen=True)
class _Planned:
    """A stage instance that needs an attempt, as `_Run._decide` decided it."""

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


class _Ordered:
    """Writes what concurrent calls print in the order of their slots.

    A later slot's output waits until every slot before it has finished.
    """

    def __init__(self, count: int) -> None:
        self._lock = threading.Lock()
        self._held: list[list[tuple[TextIO, str]]] = [[] for _ in range(count)]
        self._finished = [False] * count
        self._head = 0
        self._writers: dict[int, int] = {}
        self._streams: tuple[TextIO, TextIO] = (sys.stdout, sys.stderr)
        self._proxies: tuple[_Stream, _Stream] | None = None

    def __enter__(self) -> _Ordered:
        self._streams = (sys.stdout, sys.stderr)
        self._proxies = (_Stream(self, sys.stdout), _Stream(self, sys.stderr))
        sys.stdout, sys.stderr = self._proxies
        return self

    def __exit__(self, *_: object) -> None:
        assert self._proxies is not None
        if sys.stdout is self._proxies[0]:
            sys.stdout = self._streams[0]
        if sys.stderr is self._proxies[1]:
            sys.stderr = self._streams[1]
        with self._lock:
            self._finished = [True] * len(self._finished)
            self._advance()

    @contextlib.contextmanager
    def writer(self, slot: int) -> Iterator[None]:
        """Write this thread's output as `slot`'s until the block ends."""
        thread = threading.get_ident()
        with self._lock:
            self._writers[thread] = slot
        try:
            yield
        finally:
            with self._lock:
                self._writers.pop(thread, None)

    def finished(self, slot: int) -> None:
        with self._lock:
            self._finished[slot] = True
            self._advance()

    def write(self, stream: TextIO, text: str) -> None:
        with self._lock:
            slot = self._writers.get(threading.get_ident())
            if slot is None or slot == self._head:
                stream.write(text)
            else:
                self._held[slot].append((stream, text))

    def _advance(self) -> None:
        while self._head < len(self._held):
            for stream, text in self._held[self._head]:
                stream.write(text)
            self._held[self._head] = []
            for stream in self._streams:
                stream.flush()
            if not self._finished[self._head]:
                return
            self._head += 1


class _Stream:
    """`sys.stdout` or `sys.stderr` while `_Ordered` orders what threads write to it."""

    def __init__(self, ordered: _Ordered, stream: TextIO) -> None:
        self._ordered = ordered
        self._stream = stream

    def write(self, text: str) -> int:
        self._ordered.write(self._stream, text)
        return len(text)

    def flush(self) -> None:
        self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _bound(probe: Probe, instance: str, recorded: Any) -> Callable[[], Any]:
    """Return a call of `probe` for one recorded fact instance."""
    return lambda: probe(instance, recorded)


def _at_once(calls: Sequence[Callable[[], Any]], limit: int) -> list[tuple[bool, Any]]:
    """Make each call in up to `limit` threads, and return `(True, value)` or `(False, error)`."""

    def made(call: Callable[[], Any]) -> tuple[bool, Any]:
        try:
            return True, call()
        except Exception as error:
            return False, error

    if limit < 2 or len(calls) < 2:
        return [made(call) for call in calls]
    results: list[tuple[bool, Any]] = []
    with _Ordered(len(calls)) as output:

        def written(slot: int, call: Callable[[], Any]) -> tuple[bool, Any]:
            with output.writer(slot):
                return made(call)

        pool = ThreadPoolExecutor(min(limit, len(calls)), thread_name_prefix="narwhal-check")
        try:
            futures = [pool.submit(written, slot, call) for slot, call in enumerate(calls)]
            for slot, future in enumerate(futures):
                results.append(future.result())
                output.finished(slot)
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
    return results


class _Run:
    """One pass over the graph, holding the run record and the current value of every fact."""

    def __init__(
        self,
        runner: Runner,
        inputs: Mapping[str, Input],
        until: str | None,
        order: Sequence[str],
        *,
        dry: bool = False,
        stop: Stop | None = None,
        source: reuse.Source | None = None,
    ) -> None:
        self.runner = runner
        self.stop = stop
        self.source = source
        self.source_prints: Mapping[str, Any] | str | None = None
        self.stopped = False
        self.adopted: set[str] = set()
        self.dry = dry
        self.pending: dict[str, str] = {}
        self.unknown: list[str] = []
        self.notes: list[str] = []
        self.unobserved: dict[str, list[str]] = {}
        self.graph = runner.graph
        self.directory = runner.directory
        self.inputs = inputs
        self.until = until
        self.order = order
        self.values: dict[str, Any] = {}
        self.decisions: list[Decision] = []
        self.scopes: dict[str, tuple[str, ...]] = {}
        self.stage_instances: dict[str, tuple[str, ...]] = {}
        self.passed: set[str] = set()
        self.record: dict[str, Any] = {}
        self.opened = False
        self.salt = b""
        self.keyed: dict[str, str] = {}
        # Held while the record changes, so no thread meets a write half done.
        self.lock = threading.RLock()
        self.probed: dict[str, tuple[bool, Any]] = {}

    def execute(self) -> RunResult:
        if self.dry:
            return self._plan()
        stale = None
        try:
            stale = self._open()
            self._recover(stale)
            reached = [self.graph.stages[name] for name in self.order]
            self.runner.observer.begin(reached, self.record, self._known())
            spent: set[str] = set()
            while True:
                try:
                    for name in self.order:
                        self._sweep(self.graph.stages[name])
                    break
                except _Restart as restart:
                    for fact_key in restart.facts:
                        if fact_key in spent:
                            raise RuntimeError(f"{fact_key} was spent twice in one run") from None
                        spent.add(fact_key)
                except _Stopped:
                    self.stopped = True
                    break
        except (StageFailed, RunCancelled, HelpersSurvived) as error:
            error.stale_lock = stale
            if stale is not None:
                error.add_note(stale_notice(stale))
            raise
        finally:
            if self.opened:
                with self._writing():
                    self.record.update(lock=None, updated_at=time.time())
                    run_record.write(self.directory, self.record)
        # A restarted pass keeps the decision that ran a stage or copied evidence.
        decided: dict[str, Decision] = {}
        for decision in self.decisions:
            earlier = decided.get(decision.key)
            if decision.ran or earlier is None or not (earlier.ran or _copied(earlier)):
                decided[decision.key] = decision
        return RunResult(
            self.record["run_id"], tuple(decided.values()), stale, stopped=self.stopped
        )

    def _plan(self) -> RunResult:
        # A plan writes nothing: a directory without a salt yet decides with a passing one.
        found = None
        if self.directory.is_dir():
            found = run_record.find_salt(self.directory)
        if (self.directory / run_record.RECORD).exists():
            self.record = run_record.read(self.directory)
            self._key(self.record, found or secrets.token_bytes(SALT_BYTES))
            if self.record["target"] != self.runner.target:
                raise ValueError(f"{self.directory} holds a {self.record['target']} run")
        else:
            self._key(None, found or secrets.token_bytes(SALT_BYTES))
            self.record = {"run_id": "0" * 32, "stages": {}}
        changed: list[tuple[Stage, str]] = []
        for name in self.order:
            spec = self.graph.stages[name]
            pending = [stage for stage in self.pending if stage in self.graph.upstream(name)]
            try:
                instances = self._stage_instances(spec)
            except (ValueError, KeyError, OSError):
                if not pending:
                    raise
                self.pending[name] = name
                self.decisions.append(
                    Decision(name, True, (f"runs after {self.pending[pending[-1]]}",))
                )
                continue
            if self._concurrent(spec, instances):
                self._prefetch(spec, instances)
            for instance in instances:
                stage_key = key(spec.name, instance)
                previous = self.record["stages"].get(stage_key)
                self.unknown = []
                reasons = self._reasons(spec, instance, previous)
                invalidated = next(
                    (
                        key(source.name, at)
                        for source, at in changed
                        if source.name in self.graph.upstream(name)
                        and (source.scope != spec.scope or at == instance)
                    ),
                    None,
                )
                if invalidated is not None and not reasons:
                    reasons = [f"runs after {invalidated}, whose output changed"]
                elif self.unknown and not reasons:
                    reasons = [self._after(self.unknown[0])]
                unobserved = tuple(self.unobserved.pop(stage_key, ()))
                check, evidence = self._reuse_check(spec, instance) if reasons else (None, None)
                if check is not None and check.reusable and evidence is not None:
                    self.decisions.append(Decision(stage_key, False, tuple(reasons), (), check))
                    for fact in spec.produces:
                        self.values[key(fact, instance)] = evidence[0]["products"][fact]
                    continue
                self.decisions.append(
                    Decision(
                        stage_key,
                        bool(reasons),
                        tuple(reasons),
                        () if reasons else unobserved,
                        check,
                    )
                )
                if reasons:
                    self.pending.setdefault(name, stage_key)
                    if any(reason.startswith("output ") for reason in reasons):
                        changed.append((spec, instance))
                    for fact in spec.produces:
                        self.values.pop(key(fact, instance), None)
                else:
                    assert previous is not None
                    for fact in spec.produces:
                        if self.graph.facts[fact].kind != LIVE:
                            self.values[key(fact, instance)] = previous["products"][fact]
            self.probed.clear()
        return RunResult(self.record["run_id"], tuple(self.decisions), None, tuple(self.notes))

    @contextlib.contextmanager
    def _writing(self) -> Iterator[None]:
        """Hold SIGINT and SIGTERM, as `_held` does, and the record, while it changes."""
        with _held(), self.lock:
            yield

    def _key(self, record: dict[str, Any] | None, salt: bytes) -> None:
        """Take the run's salt, and key any unkeyed digest an earlier runner left in `record`."""
        self.salt = salt
        self.keyed = {}
        if record is not None:
            inputs = {name for name, fact in self.graph.facts.items() if fact.kind == INPUT}
            run_record.key_digests(record, salt, inputs)

    def _keyed(self, digest: str) -> str:
        if digest not in self.keyed:
            self.keyed[digest] = run_record.keyed(self.salt, digest)
        return self.keyed[digest]

    def _after(self, fact_key: str) -> str:
        """Why a stage runs after the stage that would produce `fact_key` again."""
        name, _, rest = fact_key.partition("[")
        producer = key(self.graph.producer(name), rest.removesuffix("]"))
        return f"runs after {producer} if {fact_key} changes"

    def _open(self) -> dict[str, Any] | None:
        now = time.time()
        stale = None
        for path in self.directory.iterdir():
            if _TEMPORARY.fullmatch(path.name) or run_record.SALT_TEMPORARY.fullmatch(path.name):
                path.unlink()
        if (self.directory / run_record.RECORD).exists():
            record = run_record.read(self.directory)
            if record["target"] != self.runner.target:
                raise ValueError(f"{self.directory} holds a {record['target']} run")
            if record["lock"] is not None:
                stale = record["lock"]["owner"]
                if run_record.owner_running(stale):
                    raise RunLocked(
                        self.directory, stale, "the recorded owner runs without holding run.lock"
                    )
                record["stale_locks"].append({**record["lock"], "found_at": now})
        else:
            names = (path.name for path in self.directory.iterdir())
            kept = (run_record.LOCK, run_record.SALT)
            if others := sorted(name for name in names if name not in kept):
                raise ValueError(f"{self.directory} holds {', '.join(others)} but no run record")
            record = {
                "run_id": uuid.uuid4().hex,
                "created_at": now,
                "stale_locks": [],
                "stages": {},
            }
        self._key(record, run_record.salt(self.directory))
        record.update(
            target=self.runner.target,
            narwhal_version=__version__,
            revision=self.runner.revision,
            graph_sha256=self.graph.digest(),
            updated_at=now,
            lock={"owner": run_record.owner(), "acquired_at": now},
            inputs={
                name: {"digest": self._keyed(value.digest), "source": value.source}
                for name, value in sorted(self.inputs.items())
            },
            until=self.until,
        )
        self.record = record
        with self._writing():
            run_record.write(self.directory, record)
            self.opened = True
        return stale

    def _recover(self, stale: Mapping[str, Any] | None) -> None:
        """Stop the helpers of a stage an earlier runner left running, and record it interrupted."""
        holder = run_record.describe(stale) if stale else "an earlier runner"
        for name, entry in self.record["stages"].items():
            if entry["status"] == INTERRUPTED:
                self._adopt(name, entry)
            if entry["status"] != RUNNING:
                continue
            cleanups = {}
            survivors = {}
            for evidence in sorted((self.directory / entry["directory"]).rglob("*.stage.json")):
                helper = json.loads(evidence.read_text())
                if helper.get("status") not in {"running", "recovery_required"}:
                    continue
                relative = str(evidence.relative_to(self.directory))
                cleanups[relative] = stages.recover(evidence)
                if cleanups[relative]["surviving_processes"]:
                    survivors[relative] = cleanups[relative]["surviving_processes"]
            if survivors:
                raise HelpersSurvived(name, survivors, holder)
            spec = self.graph.stages.get(entry["stage"])
            message = f"{holder} ended during this stage"
            if spec is None:
                message += ", which the current stage graph no longer has"
            entry.update(
                status=INTERRUPTED,
                ended_at=time.time(),
                failure={
                    "message": message,
                    "recovery": spec.page if spec else _GRAPH_CHANGES,
                    "context": {"owner": dict(stale) if stale else None, "helpers": cleanups},
                },
            )
            self._adopt(name, entry)
        with self._writing():
            run_record.write(self.directory, self.record)

    def _adopt(self, name: str, entry: Mapping[str, Any]) -> None:
        """Note an interrupted attempt whose action finds the work it recorded still there."""
        adopt = getattr(self.runner.actions.get(entry["stage"]), "adopt", None)
        if adopt is None or entry["stage"] not in self.graph.stages:
            return
        try:
            adopted = adopt(json.loads(json.dumps(entry)))
        except Exception as error:
            # Starting the work again could run it twice, so the pass stops here.
            error.add_note(f"adopting the interrupted attempt {entry['attempt']} of {name}")
            raise
        if adopted:
            self.adopted.add(name)

    def _instances(self, scope: str) -> tuple[str, ...]:
        if self.graph.scopes[scope].single:
            return ("",)
        if scope not in self.scopes:
            instances = tuple(self.runner.topology.instances(scope))
            for instance in instances:
                if not INSTANCE.fullmatch(instance):
                    raise ValueError(f"{scope} instance {instance!r} must match {INSTANCE.pattern}")
            if len(set(instances)) != len(instances):
                raise ValueError(f"{scope} instances repeat a name")
            self.scopes[scope] = instances
        return self.scopes[scope]

    def _stage_instances(self, spec: Stage) -> tuple[str, ...]:
        """Return the instances a stage runs for: its scope's that have its capability."""
        if spec.name not in self.stage_instances:
            instances = self._instances(spec.scope)
            capability = spec.capability
            if capability is not None:
                instances = tuple(
                    instance
                    for instance in instances
                    if self.runner.topology.capable(capability, instance)
                )
            self.stage_instances[spec.name] = instances
        return self.stage_instances[spec.name]

    def _known(self) -> dict[str, tuple[str, ...]]:
        """Return the instances of each stage the pass reaches whose scope the inputs decide."""
        known = getattr(self.runner.topology, "known", None)
        stages = [self.graph.stages[name] for name in self.order]
        if known is None:
            return {}
        return {spec.name: self._stage_instances(spec) for spec in stages if known(spec.scope)}

    def _fact_instances(self, fact: Fact) -> tuple[str, ...]:
        return self._stage_instances(self.graph.stages[self.graph.producer(fact.name)])

    def _sweep(self, spec: Stage) -> None:
        instances = self._stage_instances(spec)
        self.runner.observer.stage(spec.name, instances)
        if self._concurrent(spec, instances):
            self._together(spec, instances, first=True)
            if self._reruns_itself(spec):
                self._together(spec, instances, first=False)
            return
        for instance in instances:
            self._boundary()
            self._stage(spec, instance, first=True)
        if self._reruns_itself(spec):
            # Every instance has then passed in this run, so no later change invalidates one.
            for instance in instances:
                self._boundary()
                self._stage(spec, instance)

    def _concurrent(self, spec: Stage, instances: Sequence[str]) -> bool:
        """Whether the stage's instances run, and their live facts are checked, at once."""
        return spec.concurrent and self.runner.concurrency > 1 and len(instances) > 1

    def _boundary(self) -> None:
        """End the pass here, between two stage instances, when its `Stop` asks for it."""
        if self.stop is not None and self.stop.requested:
            raise _Stopped

    def _reruns_itself(self, spec: Stage) -> bool:
        return any(
            fact.kind == PRODUCT and self.graph.producer(fact.name) == spec.name
            for fact, _ in self.graph.reruns_of(spec.name)
        )

    def _stage(self, spec: Stage, instance: str, first: bool = False) -> bool:
        planned = self._decide(spec, instance, first)
        if planned is None:
            return False
        self._attempt(spec, instance, planned.previous, planned.reasons, resume=planned.resume)
        return True

    def _decide(self, spec: Stage, instance: str, first: bool) -> _Planned | None:
        """Decide one stage instance and record the decision; return the attempt it needs."""
        name = key(spec.name, instance)
        previous = self.record["stages"].get(name)
        reasons = self._reasons(spec, instance, previous)
        resume = bool(reasons) and self._resumes(spec, instance, previous)
        if resume:
            assert previous is not None
            reasons = [f"resumes interrupted attempt {previous['attempt']}"]
        check, evidence = (None, None)
        if reasons and not resume:
            check, evidence = self._reuse_check(spec, instance)
        if check is not None and check.reusable and evidence is not None:
            self.decisions.append(Decision(name, False, tuple(reasons), (), check))
            self._reuse(spec, instance, previous, reasons, check, evidence)
            self.runner.observer.decided(self.decisions[-1])
            return None
        if check is not None and check.mismatches:
            blocked = f"reuse of run {check.run_id} blocked: {', '.join(check.mismatches)}"
            reasons = [*reasons, blocked]
        decision = None
        if first or reasons:
            unobserved = () if reasons else tuple(self.unobserved.pop(name, ()))
            decision = Decision(name, bool(reasons), tuple(reasons), unobserved, check)
            self.decisions.append(decision)
            self.runner.observer.decided(decision)
        if not reasons:
            assert previous is not None
            for fact in spec.produces:
                if self.graph.facts[fact].kind != LIVE:
                    self.values[key(fact, instance)] = previous["products"][fact]
            return None
        assert decision is not None
        return _Planned(instance, previous, reasons, resume, decision)

    def _together(self, spec: Stage, instances: Sequence[str], *, first: bool) -> None:
        """Run a concurrent stage's instances in up to `concurrency` threads."""
        self._boundary()
        self._prefetch(spec, instances)
        try:
            planned = [
                found for instance in instances if (found := self._decide(spec, instance, first))
            ]
        finally:
            self.probed.clear()
        if not planned:
            return
        tasks: list[_Task] = []
        limit = min(self.runner.concurrency, len(planned))
        with (
            _Ordered(len(planned)) as output,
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
        output: _Ordered,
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
            if self.stop is not None and self.stop.cancelled(spec.name):
                for task in running:
                    if task.interrupted is None:
                        task.interrupted = _STOP
                        task.interruption.interrupt()
            futures = [t.future for t in running if t.future is not None]
            if len(futures) == len(running):
                wait(futures, timeout=_POLL_SECONDS, return_when=FIRST_COMPLETED)
            self._settle_ended(running, output)

    def _interrupt(self, tasks: Sequence[_Task], output: _Ordered) -> None:
        """Interrupt every running attempt, as SIGINT interrupts the main thread's."""
        while True:
            running = [t for t in tasks if not t.settled]
            for task in running:
                task.interrupted = _SIGNAL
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

    def _settle_ended(self, running: Sequence[_Task], output: _Ordered) -> None:
        """Record each attempt whose thread has ended, in instance order."""
        with self._writing():
            for task in running:
                if task.future is None or task.future.done():
                    self._settle(task)
                    output.finished(task.slot)

    def _requested(self) -> bool:
        return self.stop is not None and self.stop.requested

    def _begin(self, spec: Stage, batch: Sequence[_Planned], tasks: list[_Task]) -> list[_Task]:
        """Add concurrent attempts to `tasks`, record them running and make their directories."""
        begun = []
        for planned in batch:
            entry = self._entry(
                spec, planned.instance, planned.previous, planned.reasons, resume=planned.resume
            )
            begun.append(_Task(spec, planned.instance, planned.previous, entry, len(tasks)))
            tasks.append(begun[-1])
        if not begun:
            return begun
        try:
            with self._writing():
                for task in begun:
                    self.record["stages"][task.key] = task.entry
                run_record.write(self.directory, self.record)
        except BaseException as error:
            for task in begun:
                task.error = error
            if not isinstance(error, Exception):
                raise
            return begun
        for task, planned in zip(begun, batch, strict=True):
            directory = self.directory / task.entry["directory"]
            try:
                directory.parent.mkdir(parents=True, exist_ok=True)
                directory.mkdir(mode=0o700, exist_ok=planned.resume)
                task.context = StageContext(
                    self, spec.name, task.instance, task.entry["attempt"], directory, task.previous
                )
            except BaseException as error:
                task.error = error
                if not isinstance(error, Exception):
                    raise
        return begun

    def _work(self, task: _Task, output: _Ordered) -> None:
        """Run one attempt's action in this thread and keep what it returned for the main thread."""
        assert task.context is not None
        with output.writer(task.slot), interruptible(task.interruption):
            try:
                task.returned = self._returned(task.spec, task.context, task.entry, task.keep)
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
            self._passed(spec, instance, task.previous, entry, outputs, live, products)
            return
        error = task.error or RuntimeError(f"{task.key} returned nothing")
        task.error = error
        task.raises = self._ended(task.spec, task.entry, error, task.interrupted)

    def _conclude(self, planned: Sequence[_Planned], tasks: Sequence[_Task]) -> None:
        """End a concurrent stage after its attempts."""
        started = len(tasks)
        if started < len(planned):
            unstarted = {id(found.decision) for found in planned[started:]}
            self.decisions = [d for d in self.decisions if id(d) not in unstarted]
        failed = [task for task in tasks if task.raises is not None]
        if not failed:
            if started < len(planned):
                raise _Stopped
            return
        first = failed[0]
        assert first.raises is not None
        if isinstance(first.raises, _Restart):
            facts = [f for t in failed if isinstance(t.raises, _Restart) for f in t.raises.facts]
            raise _Restart(*facts) from first.error
        if isinstance(first.raises, StageFailed):
            first.raises.others = tuple(task.key for task in failed[1:])
            if first.raises.others:
                first.raises.add_note(f"also failed: {', '.join(first.raises.others)}")
        if first.raises is first.error:
            raise first.raises
        raise first.raises from first.error

    def _prefetch(self, spec: Stage, instances: Sequence[str]) -> None:
        """Check at once the live facts `_reasons` would check one by one for these instances."""
        checks: list[tuple[str, Callable[[], Any]]] = []
        definition = self.graph.definition(spec.name)
        for instance in instances:
            previous = self.record["stages"].get(key(spec.name, instance))
            if (
                previous is None
                or previous["status"] != PASSED
                or previous["definition"] != definition
            ):
                continue
            for fact in spec.produces:
                if self.graph.facts[fact].kind == LIVE and not self._fresh(previous, fact):
                    probe = self.runner.probes[fact]
                    recorded = previous["products"][fact]
                    checks.append((key(fact, instance), _bound(probe, instance, recorded)))
        if len(checks) < 2:
            return
        results = _at_once([call for _, call in checks], self.runner.concurrency)
        self.probed = {name: found for (name, _), found in zip(checks, results, strict=True)}

    def _probe(self, fact: str, instance: str, recorded: Any) -> Any:
        """Return a live fact's current value, from the checks `_prefetch` made or checked now."""
        found = self.probed.pop(key(fact, instance), None)
        if found is None:
            return self.runner.probes[fact](instance, recorded)
        checked, value = found
        if not checked:
            raise value
        return value

    def _resumes(self, spec: Stage, instance: str, previous: Mapping[str, Any] | None) -> bool:
        """Return whether an interrupted attempt resumes.

        An attempt that recorded no Job never resumes.
        """
        return (
            previous is not None
            and previous["status"] == INTERRUPTED
            and bool(previous["jobs"])
            and key(spec.name, instance) in self.adopted
            and previous["definition"] == self.graph.definition(spec.name)
            and previous["input_digests"] == self._digests(spec, instance, starting=True)
        )

    def _reasons(self, spec: Stage, instance: str, previous: Mapping[str, Any] | None) -> list[str]:
        if previous is None:
            return ["no attempt yet"]
        if previous["status"] == INVALIDATED:
            return [previous["invalidation"]]
        if previous["status"] != PASSED:
            return [f"attempt {previous['attempt']} {previous['status']}"]
        changed = [output["path"] for output in previous["outputs"] if not self._matches(output)]
        if changed and not self.dry:
            self._invalidate_later(spec, instance)
        reasons = [f"output {path} changed" for path in changed]
        if previous["definition"] != self.graph.definition(spec.name):
            return [*reasons, "the stage definition changed"]
        refreshed = {"input_digests": dict(previous["input_digests"])}
        for fact in spec.produces:
            if self.graph.facts[fact].kind == LIVE:
                fact_key = key(fact, instance)
                if self._fresh(previous, fact):
                    self.values[fact_key] = previous["products"][fact]
                    continue
                try:
                    current = self._probe(fact, instance, previous["products"][fact])
                except Exception as error:
                    error.add_note(f"live check of {fact_key} for {key(spec.name, instance)}")
                    raise
                if isinstance(current, Held):
                    self.values[fact_key] = previous["products"][fact]
                    if not self.dry:
                        entry = self.record["stages"][key(spec.name, instance)]
                        entry["observed_at"].pop(fact, None)
                    continue
                if isinstance(current, Unobserved):
                    if self.dry:
                        self.unobserved.setdefault(key(spec.name, instance), []).append(fact_key)
                        current = current.value
                    else:
                        current = None
                if isinstance(current, Refreshed) and not current.checked:
                    if self.dry:
                        self.notes.append(
                            f"{fact_key} restarted; run checks it first and reruns "
                            f"{key(spec.name, instance)} if the check fails"
                        )
                    else:
                        current = None
                if isinstance(current, Refreshed):
                    current = json.loads(json.dumps(current.value))
                    if self.dry:
                        if fact_key in refreshed["input_digests"]:
                            refreshed["input_digests"][fact_key] = canonical_digest(current)
                    else:
                        with self._writing():
                            entry = self.record["stages"][key(spec.name, instance)]
                            _refresh(entry, fact_key, fact, current, self.runner.clock())
                            run_record.write(self.directory, self.record)
                elif current is not None and not self.dry:
                    observed = self.record["stages"][key(spec.name, instance)]["observed_at"]
                    if canonical_digest(current) == canonical_digest(previous["products"][fact]):
                        observed[fact] = self.runner.clock()
                    else:
                        observed.pop(fact, None)
                self.values[fact_key] = current
                if current is None:
                    reasons.append(f"{fact_key} is gone")
        current_digests = self._digests(spec, instance, waiting=True)
        recorded = previous["input_digests"] if not self.dry else refreshed["input_digests"]
        reasons += [
            f"{name} changed"
            for name in sorted((set(current_digests) | set(recorded)) - set(self.unknown))
            if current_digests.get(name) != recorded.get(name)
        ]
        return reasons

    def _fresh(self, previous: Mapping[str, Any], fact: str) -> bool:
        """Whether a live fact's recorded observation is younger than its maximum age."""
        limit = self.runner.max_age.get(fact)
        observed = previous["observed_at"].get(fact)
        if limit is None or observed is None:
            return False
        return 0 <= self.runner.clock() - observed < limit

    def _invalidate_later(self, spec: Stage, instance: str) -> None:
        """Mark every passed or interrupted stage after a changed output invalidated in the record.

        An interrupted attempt's work was built from the old output, so it never resumes.
        """
        reason = f"output of {key(spec.name, instance)} changed"
        later = set(self.graph.downstream(spec.name))
        for entry in self.record["stages"].values():
            if (
                entry["stage"] in later
                and entry["status"] in (PASSED, INTERRUPTED)
                and (
                    self.graph.stages[entry["stage"]].scope != spec.scope
                    or entry["instance"] == instance
                )
            ):
                entry.update(status=INVALIDATED, invalidation=reason, failure=None)
        with self._writing():
            run_record.write(self.directory, self.record)

    def _invalidate_others(self, spec: Stage, instance: str, previous: Mapping[str, Any]) -> None:
        """Mark the stage's other instances invalidated when a product that reruns them changed."""
        for fact, _ in self.graph.reruns_of(spec.name):
            if fact.kind != PRODUCT or self.graph.producer(fact.name) != spec.name:
                continue
            fact_key = key(fact.name, instance)
            if fact.name not in previous["products"] or canonical_digest(
                previous["products"][fact.name]
            ) == canonical_digest(self.values[fact_key]):
                continue
            for other in self._stage_instances(spec):
                name = key(spec.name, other)
                entry = self.record["stages"].get(name)
                if (
                    other != instance
                    and name not in self.passed
                    and entry is not None
                    and entry["status"] == PASSED
                ):
                    entry.update(status=INVALIDATED, invalidation=f"{fact_key} changed")

    def _digests(
        self, spec: Stage, instance: str, *, starting: bool = False, waiting: bool = False
    ) -> dict[str, str]:
        """Return the digest of every fact instance whose change reruns this stage instance.

        `starting` leaves out the facts the stage produces itself.
        """
        digests = {}
        for fact, rerun in self.graph.reruns_of(spec.name):
            if starting and fact.kind != INPUT and self.graph.producer(fact.name) == spec.name:
                continue
            try:
                sources = self._sources(fact, rerun, spec, instance)
            except (ValueError, KeyError, OSError):
                if not (waiting and self.dry and self.graph.producer(fact.name) in self.pending):
                    raise
                self.unknown.append(key(fact.name, "*"))
                continue
            for source in sources:
                fact_key = key(fact.name, source)
                if self.dry and fact.kind != INPUT and fact_key not in self.values:
                    self.unknown.append(fact_key)
                    continue
                digests[fact_key] = (
                    self._keyed(self.inputs[fact.name].digest)
                    if fact.kind == INPUT
                    else canonical_digest(self.values[fact_key])
                )
        return digests

    def _sources(self, fact: Fact, rerun: Rerun, spec: Stage, instance: str) -> tuple[str, ...]:
        """Return the fact instances whose change reruns `spec` for `instance` under one rule."""
        if fact.kind == INPUT:
            return ("",)
        if fact.kind == PRODUCT and self.graph.producer(fact.name) == spec.name:
            return ()
        sources = self._fact_instances(fact)
        if rerun.via is not None:
            target = self.graph.relations[rerun.via].target
            matched = []
            for source in sources:
                related = tuple(self.runner.topology.related(rerun.via, source))
                if unknown := set(related) - set(self._instances(target)):
                    raise ValueError(f"relation {rerun.via} names unknown {target} {unknown}")
                if instance in related:
                    matched.append(source)
            return tuple(matched)
        if rerun.every or fact.scope != spec.scope:
            return sources
        return (instance,) if instance in sources else ()

    def _matches(self, output: Mapping[str, Any]) -> bool:
        path = self.directory / output["path"]
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_size == output["size"]
            and f"{stat.S_IMODE(info.st_mode):04o}" == output["mode"]
            and self._keyed("sha256:" + regular_file_digest(path)) == output["hmac_sha256"]
        )

    def _attempt(
        self,
        spec: Stage,
        instance: str,
        previous: Mapping[str, Any] | None,
        reasons: Sequence[str],
        *,
        resume: bool = False,
    ) -> None:
        name = key(spec.name, instance)
        entry = self._entry(spec, instance, previous, reasons, resume=resume)
        attempt = entry["attempt"]
        relative = Path(entry["directory"])
        directory = self.directory / relative
        try:
            # The record names the attempt before its directory exists, so a crash is recoverable.
            with self._writing():
                self.record["stages"][name] = entry
                run_record.write(self.directory, self.record)
            directory.parent.mkdir(parents=True, exist_ok=True)
            directory.mkdir(mode=0o700, exist_ok=resume)
            context = StageContext(self, spec.name, instance, attempt, directory, previous)
            outputs, live, products = self._returned(
                spec, context, entry, lambda processes: entry.update(processes=processes)
            )
        except BaseException as error:
            raised = self._ended(spec, entry, error)
            if raised is error:
                raise
            raise raised from error
        self._passed(spec, instance, previous, entry, outputs, live, products)

    def _returned(
        self,
        spec: Stage,
        context: StageContext,
        entry: dict[str, Any],
        keep: Callable[[list[dict[str, Any]]], None],
    ) -> tuple[list[dict[str, Any]], set[Path], dict[str, Any]]:
        """Run an attempt's action; return its outputs, live outputs and products."""
        self.runner.observer.started(spec.name, context.instance, context.attempt)
        outcome = self._execute(self.runner.actions[spec.name], context, entry) or Outcome()
        self.runner.observer.passed(spec.name, context.instance)
        keep(json.loads(json.dumps([dict(p) for p in outcome.processes])))
        if set(outcome.products) != set(spec.produces):
            raise ValueError(
                f"{spec.name} must return products {', '.join(spec.produces) or 'none'}"
            )
        products = json.loads(json.dumps(dict(outcome.products)))
        live = self._live(context.directory, outcome.live)
        outputs = self._outputs(context.directory, live)
        return outputs, live, products

    def _ended(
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
        if interrupted == _SIGNAL or (interrupted is None and isinstance(error, KeyboardInterrupt)):
            self._finish(spec, entry, CANCELLED, error)
            return RunCancelled(name, entry)
        if interrupted == _STOP:
            self._finish(spec, entry, CANCELLED, error)
            return _Stopped()
        if isinstance(error, (stages.StageTimeout, RemoteTimeout)):
            self._finish(spec, entry, TIMEOUT, error)
            return StageFailed(name, entry)
        if isinstance(error, Spent):
            self._finish(spec, entry, FAILED, error)
            self._spend(error)
            return _Restart(key(error.fact, error.instance))
        if isinstance(error, Interrupted):
            self._finish(spec, entry, INTERRUPTED, error)
            return StageFailed(name, entry)
        stopped = self.stop is not None and self.stop.cancelled(spec.name)
        if isinstance(error, Cancelled) and stopped:
            self._finish(spec, entry, CANCELLED, error)
            return _Stopped()
        # Only the pass's Stop cancels a stage; any other `Cancelled` is the action's failure.
        self._finish(spec, entry, FAILED, error)
        if isinstance(error, Exception):
            return StageFailed(name, entry)
        return error

    def _entry(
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
            "definition": self.graph.definition(spec.name),
            "input_digests": self._digests(spec, instance, starting=True),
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

    def _passed(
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
            self.values[key(fact, instance)] = value
        with self._writing():
            entry.update(
                status=PASSED,
                outputs=outputs,
                live_outputs=sorted(
                    os.path.relpath(path, os.path.abspath(self.directory)) for path in live
                ),
                products=dict(products),
                input_digests=self._digests(spec, instance),
                observed_at={
                    fact: self.runner.clock()
                    for fact in spec.produces
                    if self.graph.facts[fact].kind == LIVE
                },
                ended_at=time.time(),
                reused=dict(reused) if reused is not None else None,
            )
            if previous is not None:
                self._invalidate_others(spec, instance, previous)
            run_record.write(self.directory, self.record)
        self.passed.add(key(spec.name, instance))

    def _reuse_check(
        self, spec: Stage, instance: str
    ) -> tuple[ReuseCheck | None, tuple[Mapping[str, Any], tuple[reuse.Evidence, ...]] | None]:
        """Compare a reusable stage instance with the source's record of it.

        Inputs compare under the source's salt; the rest compare by value.
        """
        source = self.source
        if source is None or not spec.reusable:
            return None, None
        name = key(spec.name, instance)
        entry = source.entry(name)
        if entry is None:
            problem = f"run {source.run_id} has no {name}"
        elif entry["status"] != PASSED:
            problem = f"{name} is {entry['status']} in run {source.run_id}"
        elif entry["definition"] != self.graph.definition(spec.name):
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
        saved, self.unknown = self.unknown, []
        try:
            current = self._digests(spec, instance)
            pending = list(self.unknown)
            skipped = set(pending)
        except (ValueError, KeyError, OSError):
            if not self.dry:
                raise
            facts = {fact.name: fact for fact, _ in self.graph.reruns_of(spec.name)}
            current = {
                name: self._keyed(self.inputs[name].digest)
                for name, fact in facts.items()
                if fact.kind == INPUT
            }
            producers = {self.graph.producer(name) for name in facts if name not in current}
            waiting = [stage for stage in self.pending if stage in producers]
            pending = [f"what {', '.join(waiting) or 'earlier stages'} produce"]
            skipped = {name for name in recorded if name.partition("[")[0] not in current}
        finally:
            self.unknown = saved
        # An input that names the run, such as a fleet's uid, differs between any two runs.
        per_run = {name for name in set(current) | set(recorded) if self._per_run(name)}
        for fact_key in sorted((set(current) | set(recorded)) - skipped - per_run):
            if fact_key not in current:
                mismatches.append(f"{fact_key} is only in run {source.run_id}")
            elif fact_key not in recorded:
                mismatches.append(f"{fact_key} is not in run {source.run_id}")
            else:
                fact = self.graph.facts[fact_key.partition("[")[0]]
                theirs = (
                    run_record.keyed(source.salt, self.inputs[fact.name].digest)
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
        fact = self.graph.facts.get(fact_key.partition("[")[0])
        return fact is not None and fact.per_run

    def _compare_prints(
        self, mismatches: list[str], pending: list[str], matched: dict[str, str]
    ) -> None:
        """Compare this run's host fingerprints with the source's."""
        fingerprint = self.runner.fingerprint
        source = self.source
        if fingerprint is None or source is None:
            return
        if self.source_prints is None:
            try:
                self.source_prints = dict(fingerprint(source.read))
            except Exception as error:
                self.source_prints = f"the host fingerprints of run {source.run_id}: {error}"
        theirs = self.source_prints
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
                matched[name] = self._keyed(canonical_digest(ours[name]))

    def _read(self, name: str, path: str) -> bytes:
        """Return a verified file of a passed stage instance in this pass (see `reuse.Read`)."""
        entry = self.record["stages"].get(name)
        stage = name.partition("[")[0]
        if entry is None or entry["status"] != PASSED or (self.dry and stage in self.pending):
            raise reuse.Undecided(name)
        return reuse.read_output(self.directory, self.salt, entry, path)

    def _reuse(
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
        entry = self._entry(spec, instance, previous, reasons)
        directory = self.directory / entry["directory"]
        try:
            with self._writing():
                self.record["stages"][name] = entry
                run_record.write(self.directory, self.record)
            reuse.write(directory, files)
            if self.runner.place is not None:
                attempt = entry["attempt"]
                context = StageContext(self, spec.name, instance, attempt, directory, previous)
                self.runner.place(context, files)
            outputs = self._outputs(directory)
        except KeyboardInterrupt as error:
            self._finish(spec, entry, CANCELLED, error)
            raise RunCancelled(name, entry) from error
        except Exception as error:
            self._finish(spec, entry, FAILED, error)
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
        self._passed(spec, instance, previous, entry, outputs, frozenset(), products, reused)

    def forget(self, stage: str, instance: str) -> None:
        """Drop the record entry of `stage` for `instance`, which the stage no longer runs for."""
        if instance in self._stage_instances(self.graph.stages[stage]):
            raise ValueError(f"{key(stage, instance)} still runs, so its record stays")
        with self._writing():
            if self.record["stages"].pop(key(stage, instance), None) is not None:
                run_record.write(self.directory, self.record)

    def record_jobs(self, name: str, jobs: Sequence[str]) -> None:
        """Add Job names to a running attempt's record, and write it before any is created."""
        entry = self.record["stages"][name]
        if entry["status"] != RUNNING:
            raise ValueError(f"{name} is not running, so it creates no Job")
        added = [job for job in dict.fromkeys(jobs) if job not in entry["jobs"]]
        if invalid := [job for job in added if not run_record.JOB.fullmatch(job)]:
            raise ValueError(f"{name}: Job names must be DNS-1123 labels: {', '.join(invalid)}")
        if not added:
            return
        with self._writing():
            entry["jobs"].extend(added)
            run_record.write(self.directory, self.record)

    def record_job_uid(self, name: str, job: str, uid: str) -> None:
        """Record the uid of a Job a running attempt named and created, and write the record."""
        entry = self.record["stages"][name]
        if entry["status"] != RUNNING:
            raise ValueError(f"{name} is not running, so it creates no Job")
        if job not in entry["jobs"]:
            raise ValueError(f"{name}: Job {job} is not one this attempt recorded")
        if entry["job_uids"].get(job) == uid:
            return
        with self._writing():
            entry["job_uids"][job] = uid
            run_record.write(self.directory, self.record)

    def jobs_deleted(self, name: str, jobs: Sequence[str]) -> None:
        """Drop deleted Jobs from a running attempt's `stale_jobs`, and write the record."""
        entry = self.record["stages"][name]
        if entry["status"] != RUNNING:
            raise ValueError(f"{name} is not running, so it deletes no Job")
        if unknown := sorted(set(jobs) - set(entry["stale_jobs"])):
            raise ValueError(f"{name}: {', '.join(unknown)} are not stale Jobs of this stage")
        if not jobs:
            return
        with self._writing():
            entry["stale_jobs"] = [job for job in entry["stale_jobs"] if job not in set(jobs)]
            run_record.write(self.directory, self.record)

    def _execute(self, action: Action, context: StageContext, entry: dict) -> Outcome | None:
        if not isinstance(action, Command):
            return action(context)
        argv = [str(part) for part in action.argv(context)]
        log = context.directory / "command.log"
        with self.lock:
            entry["command"] = {
                "argv": argv,
                "cwd": entry["directory"],
                "exit_code": None,
                "log": str(log.relative_to(self.directory)),
            }
        result = stages.run(
            argv,
            stage=context.stage,
            log=log,
            cwd=context.directory,
            env=dict(action.env(context)) if action.env is not None else None,
            timeout=action.timeout,
            default_timeout=action.default_timeout,
        )
        with self.lock:
            entry["command"]["exit_code"] = result.returncode
        if result.returncode:
            raise RuntimeError(f"{argv[0]} exited {result.returncode}; inspect {log}")
        return action.outcome(context) if action.outcome is not None else None

    @staticmethod
    def _live(directory: Path, live: Sequence[Path]) -> set[Path]:
        """Return the absolute paths of `live`, each inside the attempt directory."""
        attempt = Path(os.path.abspath(directory))
        paths = set()
        for path in live:
            absolute = Path(os.path.abspath(path))
            if absolute == attempt or not absolute.is_relative_to(attempt):
                raise ValueError(f"live output {path} is not inside the attempt directory")
            paths.add(absolute)
        return paths

    def _outputs(
        self, directory: Path, live: AbstractSet[Path] = frozenset()
    ) -> list[dict[str, Any]]:
        outputs = []
        for root, directories, files in os.walk(directory):
            # A live directory's files belong to the processes that write them.
            here = Path(os.path.abspath(root))
            directories[:] = [name for name in directories if here / name not in live]
            for name in sorted(directories + files):
                path = Path(root) / name
                if here / name in live:
                    continue
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError(f"stage output {path} is not a regular file")
                outputs.append(
                    {
                        "path": str(path.relative_to(self.directory)),
                        # Keyed, since a file such as a role environment holds credentials.
                        "hmac_sha256": self._keyed("sha256:" + regular_file_digest(path)),
                        "size": info.st_size,
                        "mode": f"{stat.S_IMODE(info.st_mode):04o}",
                    }
                )
        return sorted(outputs, key=lambda output: output["path"])

    def _spend(self, error: Spent) -> None:
        """Invalidate the passed stage that produced a spent fact, so it runs again first."""
        producer = key(self.graph.producer(error.fact), error.instance)
        entry = self.record["stages"].get(producer)
        if entry is None or entry["status"] != PASSED:
            raise RuntimeError(f"{error}, and {producer} has not passed to replace it") from error
        with self._writing():
            entry.update(status=INVALIDATED, invalidation=str(error))
            run_record.write(self.directory, self.record)

    def _finish(self, spec: Stage, entry: dict, status: str, error: BaseException) -> None:
        context = getattr(error, "context", {})
        with self._writing():
            entry.update(
                status=status,
                ended_at=time.time(),
                failure={
                    "message": str(error) or type(error).__name__,
                    "recovery": spec.page,
                    "context": json.loads(json.dumps(context if isinstance(context, dict) else {})),
                },
            )
            run_record.write(self.directory, self.record)
        self.runner.observer.ended(spec.name, entry["instance"], status)


def stale_notice(stale: Mapping[str, Any]) -> str:
    """Return the line that tells the operator about a stale lock a run found."""
    return (
        f"this run found a stale lock of {run_record.describe(stale)}, which stopped without "
        "releasing the run; its owner is kept in the record's stale_locks"
    )


HELD_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def _install(handlers: Mapping[signal.Signals, Any]) -> BaseException | None:
    """Install `handlers` completely, and return the first exception a pending signal raised."""
    error: BaseException | None = None
    while True:
        try:
            for held, handler in handlers.items():
                signal.signal(held, handler)
            return error
        except BaseException as raised:
            error = error or raised


@contextlib.contextmanager
def _held() -> Iterator[None]:
    """Hold SIGINT and SIGTERM until the record write completes. They arrive right after it.

    Blocking the signals would cover only the main thread, so it swaps in handlers that note them.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    pending: list[int] = []

    def defer(signum: int, _frame: object) -> None:
        pending.append(signum)

    previous = {
        held: signal.SIG_DFL if handler is None else handler
        for held, handler in ((held, signal.getsignal(held)) for held in HELD_SIGNALS)
    }
    if early := _install(dict.fromkeys(HELD_SIGNALS, defer)):
        _install(previous)
        raise early
    try:
        yield
    finally:
        late = _install(previous)
        for signum in dict.fromkeys(pending):
            signal.raise_signal(signum)
        if late is not None:
            raise late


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
