from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..contracts import JOURNAL, writer_contract
from ..provenance import stamp_line


@dataclass
class RunJournal:
    path: Path
    _fh: Any = None
    started: float = field(default_factory=time.time)
    run: str = ""
    extra: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        self.run = self.run or f"{int(self.started)}-{uuid.uuid4().hex[:8]}"

    def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("a", buffering=1)
        self._fh.write(stamp_line(self.extra, contract=JOURNAL))

    def write(self, row: dict[str, Any]) -> None:
        if self._fh is not None:
            spec = writer_contract(JOURNAL, row)
            line = {"schema": spec.schema, "schema_version": spec.current, "run": self.run, **row}
            self._fh.write(json.dumps(line) + "\n")

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
