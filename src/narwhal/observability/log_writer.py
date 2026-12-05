"""Log handlers that write from a thread, so a slow log file or pipe never blocks the event loop."""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Iterable

STOP_TIMEOUT_S = 5.0


class DeferredHandler(logging.Handler):
    """Handler that passes each record to another handler on the writer thread."""

    def __init__(self, target: logging.Handler, writer: LogWriter) -> None:
        super().__init__(target.level)
        self.target = target
        self.writer = writer

    def emit(self, record: logging.LogRecord) -> None:
        """Queue the record for the target handler."""
        self.writer.put(self.target, record)


class LogWriter:
    """Thread that writes the records of deferred handlers in the order they were logged."""

    def __init__(self, loggers: Iterable[logging.Logger]) -> None:
        self._records: queue.SimpleQueue[tuple[logging.Handler, logging.LogRecord] | None] = (
            queue.SimpleQueue()
        )
        self._thread = threading.Thread(target=self._drain, name="log-writer", daemon=True)
        self._loggers = list(loggers)
        self._thread.start()
        for logger in self._loggers:
            logger.handlers = [DeferredHandler(handler, self) for handler in logger.handlers]

    def put(self, handler: logging.Handler, record: logging.LogRecord) -> None:
        """Queue a record for a handler."""
        self._records.put((handler, record))

    def stop(self) -> None:
        """Give the loggers their own handlers again, then wait up to 5 s for the queued records."""
        for logger in self._loggers:
            logger.handlers = [
                handler.target if isinstance(handler, DeferredHandler) else handler
                for handler in logger.handlers
            ]
        if self._thread.is_alive():
            self._records.put(None)
            self._thread.join(STOP_TIMEOUT_S)

    def _drain(self) -> None:
        while (item := self._records.get()) is not None:
            handler, record = item
            handler.handle(record)


def defer_handlers(loggers: Iterable[logging.Logger]) -> LogWriter:
    """Write the records of every handler of the loggers from one thread, until `stop`."""
    return LogWriter(loggers)
