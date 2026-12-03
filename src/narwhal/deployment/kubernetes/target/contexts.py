"""Stage contexts for the Jobs that run outside a stage."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ...pipeline import run_record

KEY_CHECK = "key-check"


@dataclass
class LiveContext:
    """Context for the Jobs of live checks, kept under the live directory of the run."""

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
    """Context for the Jobs of fleet requests, kept under the fleet directory of the run."""

    stage: str = "fleet"

    def __post_init__(self) -> None:
        super().__post_init__()
        self.directory = self.run_directory / "fleet"


@dataclass
class KeyContext:
    """Context for the key-check Job."""

    directory: Path
    stage: str = KEY_CHECK
    instance: str = ""
