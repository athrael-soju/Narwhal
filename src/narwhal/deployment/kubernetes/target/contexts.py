"""The parts of a stage context that Jobs outside a stage attempt use."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ...pipeline import run_record

KEY_CHECK = "key-check"


@dataclass
class LiveContext:
    """The parts of a stage context a live probe's Job uses."""

    run_directory: Path
    stage: str = "live"
    instance: str = ""
    attempt: int = 0

    def __post_init__(self) -> None:
        self.directory = self.run_directory / "live"
        self.run_id = str(run_record.read(self.run_directory)["run_id"])
        self.attempt = 0


@dataclass
class FleetContext(LiveContext):
    """The parts of a stage context a fleet request's Job uses."""

    stage: str = "fleet"

    def __post_init__(self) -> None:
        super().__post_init__()
        self.directory = self.run_directory / "fleet"


@dataclass
class KeyContext:
    """The parts of a stage context the key check's Job uses: where its log goes."""

    directory: Path
    stage: str = KEY_CHECK
    instance: str = ""
