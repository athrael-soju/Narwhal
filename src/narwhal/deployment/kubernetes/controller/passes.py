"""One reconcile pass of a fleet: its record, outcome and the notes it logs."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from ...pipeline.runner.contract import Stop

MESSAGE_MAX = 32768


def message(text: str) -> str:
    """Return `text` cut to the status message limit."""
    return text if len(text) <= MESSAGE_MAX else text[: MESSAGE_MAX - 3] + "..."


@dataclass
class Pass:
    """The pass running now."""

    key: str
    uid: str
    generation: int
    digests: dict[str, str]
    stop: Stop = field(default_factory=Stop)


@dataclass
class Outcome:
    """How a reconcile left the fleet: the status reasons it reports."""

    stalled: tuple[str, str] | None = None
    not_ready: str = "Stalled"
    retrying: str | None = None
    stopping: bool = False
    stopped: bool = False


def outcome_line(outcome: Outcome) -> tuple[int, str]:
    """Return the log level and text of a pass's outcome."""
    if outcome.stalled is not None:
        return logging.WARNING, f"stalled: {outcome.stalled[1]}"
    if outcome.stopped:
        return logging.INFO, "the fleet is stopped"
    if outcome.stopping:
        return logging.INFO, "the fleet stops"
    if outcome.retrying:
        return logging.WARNING, f"retrying: {outcome.retrying}"
    return logging.INFO, "passed"


@dataclass
class Said:
    """What the controller last logged of a fleet's passes."""

    lines: tuple[str, ...]
    at: float
    quiet: int = 0


@dataclass
class PassNotes:
    """What one reconcile found to log: whether it ran a stage, and the routes it held."""

    started: float
    ran: bool = False
    notes: list[str] = field(default_factory=list)
