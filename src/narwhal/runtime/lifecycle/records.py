"""Records of engine drains, membership changes and readmission validation."""

from __future__ import annotations

from dataclasses import dataclass, field


class LifecycleError(ValueError):
    """Lifecycle request refused by the router."""

    pass


@dataclass
class DrainRecord:
    """State of one engine through drain, restart and readmission."""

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
    """Counts of join and leave outcomes."""

    joins: dict[str, int] = field(default_factory=lambda: dict.fromkeys(JOIN_OUTCOMES, 0))
    leaves: dict[str, int] = field(default_factory=lambda: dict.fromkeys(LEAVE_OUTCOMES, 0))


@dataclass
class ValidationOutcome:
    """Checks passed and failed by each engine in a readmission validation."""

    starts: dict[str, float] = field(default_factory=dict)
    checks: dict[str, list[str]] = field(default_factory=dict)
    failures: dict[str, list[str]] = field(default_factory=dict)
    fabric: dict[str, int] = field(default_factory=dict)
    local: dict[str, int] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        """Whether no engine failed a check."""
        return not self.failures

    @property
    def inconclusive(self) -> bool:
        """Whether every failed check failed for lack of the router's own resources."""
        return bool(self.failures) and all(
            len(failures) == self.local.get(iid, 0) for iid, failures in self.failures.items()
        )

    def ok(self, iid: str, message: str) -> None:
        """Record a check passed by an engine."""
        self.checks.setdefault(iid, []).append(message)

    def fail(self, iid: str, message: str) -> None:
        """Record a check failed by an engine."""
        self.failures.setdefault(iid, []).append(message)

    def fail_local(self, iid: str, message: str) -> None:
        """Record a check that the router could not run for lack of its own resources."""
        self.fail(iid, f"{message} (the router ran out of its own resources)")
        self.local[iid] = self.local.get(iid, 0) + 1

    def fail_fabric(self, iid: str, message: str) -> None:
        """Record a failed handoff over the transfer fabric of an engine."""
        self.fail(iid, message)
        self.fabric[iid] = self.fabric.get(iid, 0) + 1

    def fabric_only(self, iid: str) -> bool:
        """Whether every failure of an engine is a fabric failure."""
        failures = self.failures.get(iid, [])
        return bool(failures) and len(failures) == self.fabric.get(iid, 0)
