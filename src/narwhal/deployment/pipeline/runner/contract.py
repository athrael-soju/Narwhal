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
    products: Mapping[str, Any] = field(default_factory=dict)
    processes: tuple[Mapping[str, Any], ...] = ()
    live: tuple[Path, ...] = ()


@dataclass(frozen=True)
class Command:
    argv: Callable[[StageContext], Sequence[str]]
    env: Callable[[StageContext], Mapping[str, str]] | None = None
    timeout: float | None = None
    default_timeout: float = 300
    outcome: Callable[[StageContext], Outcome] | None = None


@dataclass(frozen=True)
class Refreshed:
    value: Any
    checked: bool = True


@dataclass(frozen=True)
class Unobserved:
    value: Any


@dataclass(frozen=True)
class Held:
    value: Any


@dataclass(frozen=True)
class Adoptable:
    action: Callable[[StageContext], Outcome | None]
    adopt: Callable[[Mapping[str, Any]], bool]

    def __call__(self, context: StageContext) -> Outcome | None:
        return self.action(context)


class Stop:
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
    pass


class Interrupted(Exception):
    pass


def check_source(directory: Path, run: Path) -> None:
    if directory.resolve() == run.resolve():
        raise ValueError(f"{directory} is the run directory itself, not an earlier run")
    if not directory.is_dir():
        raise ValueError(f"{directory} is not a run directory to reuse")
    check_directory(directory)


def check_directory(directory: Path) -> None:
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


Probe = Callable[[str, Any], Any]


@dataclass(frozen=True)
class LiveCheck:
    key: str
    stage: str
    state: str
    detail: str = ""


class Topology(Protocol):
    def instances(self, scope: str) -> Sequence[str]: ...

    def capable(self, capability: str, instance: str) -> bool: ...

    def related(self, relation: str, instance: str) -> Sequence[str]: ...


@dataclass(frozen=True)
class StaticTopology:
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
    key: str
    ran: bool
    reasons: tuple[str, ...]
    unobserved: tuple[str, ...] = ()
    reuse: ReuseCheck | None = None


def copied(decision: Decision) -> bool:
    return decision.reuse is not None and decision.reuse.reusable


class Observer:
    def begin(
        self,
        stages: Sequence[Stage],
        record: Mapping[str, Any],
        instances: Mapping[str, Sequence[str]],
    ) -> None:
        pass

    def stage(self, name: str, instances: Sequence[str]) -> None:
        pass

    def decided(self, decision: Decision) -> None:
        pass

    def started(self, stage: str, instance: str, attempt: int) -> None:
        pass

    def passed(self, stage: str, instance: str) -> None:
        pass

    def ended(self, stage: str, instance: str, status: str) -> None:
        pass


@dataclass(frozen=True)
class RunResult:
    run_id: str
    decisions: tuple[Decision, ...]
    stale_lock: Mapping[str, Any] | None
    notes: tuple[str, ...] = ()
    stopped: bool = False


class StageFailed(RuntimeError):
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
    def __init__(self, key: str, record: Mapping[str, Any]) -> None:
        self.key = key
        self.record = record
        self.stale_lock: Mapping[str, Any] | None = None
        super().__init__(f"{key} cancelled; inspect {record['directory']}")


class Spent(RuntimeError):
    def __init__(self, fact: str, instance: str, reason: str) -> None:
        self.fact = fact
        self.instance = instance
        super().__init__(f"{key(fact, instance)} is spent: {reason}")


class Restart(Exception):
    def __init__(self, *facts: str) -> None:
        self.facts = facts
        super().__init__(", ".join(facts))


class Stopped(Exception):
    pass


class HelpersSurvived(RuntimeError):
    def __init__(self, key: str, survivors: Mapping[str, Any], holder: str) -> None:
        self.key = key
        self.survivors = survivors
        self.stale_lock: Mapping[str, Any] | None = None
        super().__init__(
            f"{key}: helper processes {dict(survivors)} of {holder} survived cleanup; "
            "stop them and run again"
        )
