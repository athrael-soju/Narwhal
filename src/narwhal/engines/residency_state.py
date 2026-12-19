"""File that keeps the residency index of a sidecar across restarts beside one engine process."""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from typing import Any, BinaryIO

import msgpack  # type: ignore[import-untyped]

from ..contracts import RESIDENCY_STATE, validate_document, versioned
from ..files import pending_names, private_replacement
from .attestation import EngineIdentity
from .residency import Records, ResidencyIndex

SAVE_INTERVAL_S = 10.0
RECORDS_PER_WRITE = 1024
log = logging.getLogger("narwhal.residency")


def _pack(packer: Any, stream: BinaryIO, value: Any) -> None:
    # Packs the same bytes as `msgpack.packb` of the document with every `Records` as a list.
    if isinstance(value, Records):
        packer.pack_array_header(len(value))
        for count, record in enumerate(value, start=1):
            packer.pack(record)
            if count % RECORDS_PER_WRITE == 0:
                stream.write(packer.bytes())
                packer.reset()
    elif isinstance(value, dict):
        packer.pack_map_header(len(value))
        for key, item in value.items():
            packer.pack(key)
            _pack(packer, stream, item)
    elif isinstance(value, list):
        packer.pack_array_header(len(value))
        for item in value:
            _pack(packer, stream, item)
    else:
        packer.pack(value)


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
        """Load the saved index of the same engine process into an empty index."""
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
        contents = index.contents()
        if contents is None or contents["sequence"] == self.saved:
            return
        document = versioned(RESIDENCY_STATE, {"engine": self.engine, "index": contents})
        try:
            with private_replacement(self.path) as stream:
                packer = msgpack.Packer(use_bin_type=True, autoreset=False)
                _pack(packer, stream, document)
                stream.write(packer.bytes())
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            if not self.failing:
                log.warning("cannot save the residency index to %s: %s", self.path, exc)
            self.failing = True
            return
        self.saved, self.failing = contents["sequence"], False
