"""File that keeps the residency index of a sidecar across restarts beside one engine process."""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path

import msgpack  # type: ignore[import-untyped]

from ..contracts import RESIDENCY_STATE, validate_document, versioned
from ..files import pending_names, replace_private
from .attestation import EngineIdentity
from .residency import ResidencyIndex

SAVE_INTERVAL_S = 10.0
log = logging.getLogger("narwhal.residency")


class ResidencyState:
    """Saved residency index of a sidecar, bound to the engine process whose events built it."""

    def __init__(self, path: Path, engine: EngineIdentity) -> None:
        self.path = path
        self.engine = {
            "version": engine.version,
            "process_start_time_seconds": engine.process_start_time_seconds,
        }
        self.saved: int | None = None
        self.failing = False

    def restore(self, index: ResidencyIndex) -> bool:
        """Load the saved index of the same engine process into an empty index.

        It first deletes the temporary files of writes that a stopped sidecar left unfinished.
        """
        pending = pending_names(self.path.name)
        with contextlib.suppress(OSError):
            for stale in self.path.parent.iterdir():
                if pending.fullmatch(stale.name):
                    stale.unlink(missing_ok=True)
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return False
        try:
            document = msgpack.unpackb(raw, raw=False, strict_map_key=False)
        except (ValueError, TypeError, msgpack.UnpackException) as exc:
            raise ValueError(f"unreadable msgpack: {exc}") from exc
        del raw  # frees the file contents before the index is rebuilt from the decoded copy
        validate_document(document, RESIDENCY_STATE)
        if document.get("engine") != self.engine:
            raise ValueError("it belongs to another engine process")
        index.restore(document.get("index"))
        self.saved = index.sequence
        return True

    def save(self, index: ResidencyIndex) -> None:
        """Write the index when it is known and has applied a batch since the last write."""
        if index.sequence == self.saved:
            return
        state = index.state()
        if state is None or state["sequence"] == self.saved:
            return
        document = versioned(RESIDENCY_STATE, {"engine": self.engine, "index": state})
        try:
            replace_private(self.path, msgpack.packb(document, use_bin_type=True))
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            if not self.failing:
                log.warning("cannot save the residency index to %s: %s", self.path, exc)
            self.failing = True
            return
        self.saved, self.failing = state["sequence"], False
