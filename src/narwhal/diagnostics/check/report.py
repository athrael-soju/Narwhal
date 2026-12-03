from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Report:
    failed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    hca_unchecked: list[str] = field(default_factory=list)
    pairs: list[dict[str, object]] = field(default_factory=list)
    calibration: dict[str, object] = field(default_factory=dict)

    def ok(self, msg: str) -> None:
        print(f"  ok    {msg}")

    def fail(self, msg: str) -> None:
        print(f"  FAIL  {msg}")
        self.failed.append(msg)

    def skip(self, msg: str) -> None:
        print(f"  SKIP  {msg}")
        self.skipped.append(msg)

    def warn(self, msg: str) -> None:
        print(f"  WARN  {msg}")
        self.warnings.append(msg)
