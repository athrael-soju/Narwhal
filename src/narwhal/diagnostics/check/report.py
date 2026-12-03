"""Preflight report of gate outcomes."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Report:
    """Gate outcomes of one preflight run, printed as they are recorded."""

    failed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    hca_unchecked: list[str] = field(default_factory=list)
    pairs: list[dict[str, object]] = field(default_factory=list)
    calibration: dict[str, object] = field(default_factory=dict)

    def ok(self, msg: str) -> None:
        """Print a passed check."""
        print(f"  ok    {msg}")

    def fail(self, msg: str) -> None:
        """Record and print a failed check."""
        print(f"  FAIL  {msg}")
        self.failed.append(msg)

    def skip(self, msg: str) -> None:
        """Record and print a skipped check."""
        print(f"  SKIP  {msg}")
        self.skipped.append(msg)

    def warn(self, msg: str) -> None:
        """Record and print a warning."""
        print(f"  WARN  {msg}")
        self.warnings.append(msg)
