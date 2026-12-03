from __future__ import annotations

from dataclasses import dataclass, field


class LifecycleError(ValueError):
    pass


@dataclass
class DrainRecord:
    iid: str
    state: str
    requested_at: float
    deadline_at: float
    restart_required: bool = True
    wave_id: str = ""
    old_process_start: float | None = None
    new_process_start: float | None = None
    error: str = ""
    checks: list[str] = field(default_factory=list)
    leaving: bool = False


JOIN_OUTCOMES = ("joined", "refused")
LEAVE_OUTCOMES = ("left", "refused", "cancelled")


@dataclass
class MembershipCounts:
    joins: dict[str, int] = field(default_factory=lambda: dict.fromkeys(JOIN_OUTCOMES, 0))
    leaves: dict[str, int] = field(default_factory=lambda: dict.fromkeys(LEAVE_OUTCOMES, 0))


@dataclass
class ValidationOutcome:
    starts: dict[str, float] = field(default_factory=dict)
    checks: dict[str, list[str]] = field(default_factory=dict)
    failures: dict[str, list[str]] = field(default_factory=dict)
    fabric: dict[str, int] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return not self.failures

    def ok(self, iid: str, message: str) -> None:
        self.checks.setdefault(iid, []).append(message)

    def fail(self, iid: str, message: str) -> None:
        self.failures.setdefault(iid, []).append(message)

    def fail_fabric(self, iid: str, message: str) -> None:
        self.fail(iid, message)
        self.fabric[iid] = self.fabric.get(iid, 0) + 1

    def fabric_only(self, iid: str) -> bool:
        failures = self.failures.get(iid, [])
        return bool(failures) and len(failures) == self.fabric.get(iid, 0)
