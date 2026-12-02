"""One execution of a stage graph: planning, dispatch, settling and the run record."""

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
from collections.abc import Callable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from narwhal import __version__
from narwhal.files import regular_file_digest

from ...launch_engine.runtime import SALT_BYTES
from ...provision import reuse
from .. import run_record, stages
from ..graph import INPUT, LIVE, PRODUCT, Fact, Stage
from ..run_record import (
    INSTANCE,
    INTERRUPTED,
    INVALIDATED,
    PASSED,
    RUNNING,
    RunLocked,
    key,
)
from . import contract, freshness, records, reusing, scheduling
from .context import StageContext
from .contract import (
    Action,
    Command,
    Decision,
    HelpersSurvived,
    Input,
    Outcome,
    Probe,
    RunCancelled,
    RunResult,
    Spent,
    StageFailed,
    Stop,
)

if TYPE_CHECKING:
    from .runner import Runner

_TEMPORARY = re.compile(r"\." + re.escape(run_record.RECORD) + r"-[0-9a-f]{32}")


_GRAPH_CHANGES = "Deploy.md#rerunning-after-a-change"


SIGNAL = "signal"


STOP = "stop"


class Ordered:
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

    def __enter__(self) -> Ordered:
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
        """Mark `slot` finished and release the output held behind it."""
        with self._lock:
            self._finished[slot] = True
            self._advance()

    def write(self, stream: TextIO, text: str) -> None:
        """Write `text` now for the head slot, or hold it until its slot is the head."""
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
    """`sys.stdout` or `sys.stderr` while `Ordered` orders what threads write to it."""

    def __init__(self, ordered: Ordered, stream: TextIO) -> None:
        self._ordered = ordered
        self._stream = stream

    def write(self, text: str) -> int:
        self._ordered.write(self._stream, text)
        return len(text)

    def flush(self) -> None:
        self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def bound_probe(probe: Probe, instance: str, recorded: Any) -> Callable[[], Any]:
    """Return a call of `probe` for one recorded fact instance."""
    return lambda: probe(instance, recorded)


def at_once(calls: Sequence[Callable[[], Any]], limit: int) -> list[tuple[bool, Any]]:
    """Make each call in up to `limit` threads, and return `(True, value)` or `(False, error)`."""

    def made(call: Callable[[], Any]) -> tuple[bool, Any]:
        try:
            return True, call()
        except Exception as error:
            return False, error

    if limit < 2 or len(calls) < 2:
        return [made(call) for call in calls]
    results: list[tuple[bool, Any]] = []
    with Ordered(len(calls)) as output:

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


class Run:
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
        self.scheduler = scheduling.Scheduler(self)
        self.freshness = freshness.Freshness(self)
        self.records = records.Records(self)
        self.reuser = reusing.Reuse(self)

    def execute(self) -> RunResult:
        """Run or plan the stages and return the result."""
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
                except contract.Restart as restart:
                    for fact_key in restart.facts:
                        if fact_key in spent:
                            raise RuntimeError(f"{fact_key} was spent twice in one run") from None
                        spent.add(fact_key)
                except contract.Stopped:
                    self.stopped = True
                    break
        except (StageFailed, RunCancelled, HelpersSurvived) as error:
            error.stale_lock = stale
            if stale is not None:
                error.add_note(stale_notice(stale))
            raise
        finally:
            if self.opened:
                with self.writing():
                    self.record.update(lock=None, updated_at=time.time())
                    run_record.write(self.directory, self.record)
        # A restarted pass keeps the decision that ran a stage or copied evidence.
        decided: dict[str, Decision] = {}
        for decision in self.decisions:
            earlier = decided.get(decision.key)
            if decision.ran or earlier is None or not (earlier.ran or contract.copied(earlier)):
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
                instances = self.instances_of(spec)
            except (ValueError, KeyError, OSError):
                if not pending:
                    raise
                self.pending[name] = name
                self.decisions.append(
                    Decision(name, True, (f"runs after {self.pending[pending[-1]]}",))
                )
                continue
            if self._concurrent(spec, instances):
                self.prefetch(spec, instances)
            for instance in instances:
                stage_key = key(spec.name, instance)
                previous = self.record["stages"].get(stage_key)
                self.unknown = []
                reasons = self.freshness.reasons(spec, instance, previous)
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
                check, evidence = (
                    self.reuser.reuse_check(spec, instance) if reasons else (None, None)
                )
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
    def writing(self) -> Iterator[None]:
        """Hold SIGINT and SIGTERM, as `signals_held` does, and the record, while it changes."""
        with signals_held(), self.lock:
            yield

    def _key(self, record: dict[str, Any] | None, salt: bytes) -> None:
        """Take the run's salt, and key any unkeyed digest an earlier runner left in `record`."""
        self.salt = salt
        self.keyed = {}
        if record is not None:
            inputs = {name for name, fact in self.graph.facts.items() if fact.kind == INPUT}
            run_record.key_digests(record, salt, inputs)

    def keyed_digest(self, digest: str) -> str:
        """Return `digest` keyed with the run's salt."""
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
                name: {"digest": self.keyed_digest(value.digest), "source": value.source}
                for name, value in sorted(self.inputs.items())
            },
            until=self.until,
        )
        self.record = record
        with self.writing():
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
        with self.writing():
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

    def instances(self, scope: str) -> tuple[str, ...]:
        """Return the checked instances of `scope`."""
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

    def instances_of(self, spec: Stage) -> tuple[str, ...]:
        """Return the instances a stage runs for: its scope's that have its capability."""
        if spec.name not in self.stage_instances:
            instances = self.instances(spec.scope)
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
        return {spec.name: self.instances_of(spec) for spec in stages if known(spec.scope)}

    def fact_instances(self, fact: Fact) -> tuple[str, ...]:
        """Return the instances of the stage that produces `fact`."""
        return self.instances_of(self.graph.stages[self.graph.producer(fact.name)])

    def _sweep(self, spec: Stage) -> None:
        instances = self.instances_of(spec)
        self.runner.observer.stage(spec.name, instances)
        if self._concurrent(spec, instances):
            self.scheduler.together(spec, instances, first=True)
            if self._reruns_itself(spec):
                self.scheduler.together(spec, instances, first=False)
            return
        for instance in instances:
            self.boundary()
            self._stage(spec, instance, first=True)
        if self._reruns_itself(spec):
            # Every instance has then passed in this run, so no later change invalidates one.
            for instance in instances:
                self.boundary()
                self._stage(spec, instance)

    def _concurrent(self, spec: Stage, instances: Sequence[str]) -> bool:
        """Whether the stage's instances run, and their live facts are checked, at once."""
        return spec.concurrent and self.runner.concurrency > 1 and len(instances) > 1

    def boundary(self) -> None:
        """End the pass here, between two stage instances, when its `Stop` asks for it."""
        if self.stop is not None and self.stop.requested:
            raise contract.Stopped

    def _reruns_itself(self, spec: Stage) -> bool:
        return any(
            fact.kind == PRODUCT and self.graph.producer(fact.name) == spec.name
            for fact, _ in self.graph.reruns_of(spec.name)
        )

    def _stage(self, spec: Stage, instance: str, first: bool = False) -> bool:
        planned = self.scheduler.decide(spec, instance, first)
        if planned is None:
            return False
        self.records.attempt(
            spec, instance, planned.previous, planned.reasons, resume=planned.resume
        )
        return True

    def prefetch(self, spec: Stage, instances: Sequence[str]) -> None:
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
                if self.graph.facts[fact].kind == LIVE and not self.freshness.fresh(previous, fact):
                    probe = self.runner.probes[fact]
                    recorded = previous["products"][fact]
                    checks.append((key(fact, instance), bound_probe(probe, instance, recorded)))
        if len(checks) < 2:
            return
        results = at_once([call for _, call in checks], self.runner.concurrency)
        self.probed = {name: found for (name, _), found in zip(checks, results, strict=True)}

    def probe(self, fact: str, instance: str, recorded: Any) -> Any:
        """Return a live fact's current value, from the checks `_prefetch` made or checked now."""
        found = self.probed.pop(key(fact, instance), None)
        if found is None:
            return self.runner.probes[fact](instance, recorded)
        checked, value = found
        if not checked:
            raise value
        return value

    def execute_action(self, action: Action, context: StageContext, entry: dict) -> Outcome | None:
        """Run `action` for `context`, recording a command's argv and exit code in `entry`."""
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
    def live_paths(directory: Path, live: Sequence[Path]) -> set[Path]:
        """Return the absolute paths of `live`, each inside the attempt directory."""
        attempt = Path(os.path.abspath(directory))
        paths = set()
        for path in live:
            absolute = Path(os.path.abspath(path))
            if absolute == attempt or not absolute.is_relative_to(attempt):
                raise ValueError(f"live output {path} is not inside the attempt directory")
            paths.add(absolute)
        return paths

    def outputs(
        self, directory: Path, live: AbstractSet[Path] = frozenset()
    ) -> list[dict[str, Any]]:
        """Return the record of each regular file under `directory`, skipping `live` directories."""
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
                        "hmac_sha256": self.keyed_digest("sha256:" + regular_file_digest(path)),
                        "size": info.st_size,
                        "mode": f"{stat.S_IMODE(info.st_mode):04o}",
                    }
                )
        return sorted(outputs, key=lambda output: output["path"])

    def spend(self, error: Spent) -> None:
        """Invalidate the passed stage that produced a spent fact, so it runs again first."""
        producer = key(self.graph.producer(error.fact), error.instance)
        entry = self.record["stages"].get(producer)
        if entry is None or entry["status"] != PASSED:
            raise RuntimeError(f"{error}, and {producer} has not passed to replace it") from error
        with self.writing():
            entry.update(status=INVALIDATED, invalidation=str(error))
            run_record.write(self.directory, self.record)

    def finish(self, spec: Stage, entry: dict, status: str, error: BaseException) -> None:
        """Record that `entry` ended with `status` because of `error`."""
        context = getattr(error, "context", {})
        with self.writing():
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
def signals_held() -> Iterator[None]:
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
