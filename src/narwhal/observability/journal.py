"""JSON Lines journal of a process run."""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..contracts import JOURNAL, writer_contract
from ..provenance import stamp_line

log = logging.getLogger(__name__)


def rotated_path(path: Path) -> Path:
    """Path of the journal file that rotation moved aside."""
    return path.with_name(path.name + ".1")


def journal_files(path: Path) -> list[Path]:
    """Existing files of a journal, oldest first."""
    return [file for file in (rotated_path(path), path) if file.exists()]


def _trim(path: Path, size: int) -> None:
    """Keep the newest whole rows of a file, within a size, without using more disk space."""
    with path.open("r+b") as source, path.open("r+b") as target:
        source.seek(-size, os.SEEK_END)
        source.readline()
        while block := source.read(1024 * 1024):
            target.write(block)
        target.truncate()


@dataclass
class RunJournal:
    """Journal file with the journal schema and the run ID on each row.

    A thread writes the rows, so a slow disk never blocks the event loop of the writer.
    """

    path: Path
    _fh: Any = None
    started: float = field(default_factory=time.time)
    run: str = ""
    extra: dict[str, Any] | None = None
    max_bytes: int | None = None
    _size: int = 0
    _rows: queue.SimpleQueue[str | threading.Event | None] = field(
        default_factory=queue.SimpleQueue
    )
    _writer: threading.Thread | None = None

    def __post_init__(self) -> None:
        self.run = self.run or f"{int(self.started)}-{uuid.uuid4().hex[:8]}"

    def open(self) -> None:
        """Open the journal for appending and write the metadata row, closing it first if open."""
        self.close()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for file in journal_files(self.path):
            if self.max_bytes is not None and not self._fits(file.stat().st_size, ""):
                log.warning("journal file %s exceeds its limit; keeping its newest rows", file)
                _trim(file, self.max_bytes // 2)
        self._start_file()
        self._writer = threading.Thread(target=self._drain, name="journal-writer", daemon=True)
        self._writer.start()

    def write(self, row: dict[str, Any]) -> None:
        """Queue one row for the open journal."""
        if self._fh is not None:
            spec = writer_contract(JOURNAL, row)
            line = {"schema": spec.schema, "schema_version": spec.current, "run": self.run, **row}
            self._rows.put(json.dumps(line) + "\n")

    def flush(self) -> None:
        """Wait until the file holds every row queued so far."""
        if self._writer is not None and self._writer.is_alive():
            written = threading.Event()
            self._rows.put(written)
            written.wait()

    def close(self) -> None:
        """Write the queued rows and close the journal file."""
        if self._writer is not None:
            self._rows.put(None)
            self._writer.join()
            self._writer = None
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    def _start_file(self, line: str = "") -> None:
        stamp = stamp_line(self.extra, contract=JOURNAL)
        if self.path.exists() and not self._fits(self.path.stat().st_size, stamp + line):
            self.path.replace(rotated_path(self.path))
        self._fh = self.path.open("a", buffering=1)
        self._size = self.path.stat().st_size
        self._put(stamp)

    def _fits(self, size: int, text: str) -> bool:
        # Each of the two files holds at most half the limit, so both fit the limit together.
        return self.max_bytes is None or size + len(text) <= self.max_bytes // 2

    def _put(self, line: str) -> None:
        self._fh.write(line)
        self._size += len(line)

    def _rotate_for(self, line: str) -> None:
        # A failed rotation leaves the file closed, and the next row opens it again.
        if self._fh.closed or not self._fits(self._size, line):
            self._fh.close()
            self._start_file(line)

    def _drain(self) -> None:
        failed = False
        while (item := self._rows.get()) is not None:
            if isinstance(item, threading.Event):
                item.set()
                continue
            try:
                self._rotate_for(item)
                self._put(item)
                failed = False
            except OSError as error:
                if not failed:
                    log.warning("journal write to %s failed: %s", self.path, error)
                failed = True
