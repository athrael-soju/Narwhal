"""Command results in JSON, with status, data, artifacts and redacted errors."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

import httpx

from .contracts import COMMAND_RESULT, CONTRACTS, versioned
from .redaction import Redactor

EXIT_CODES = {
    "success": 0,
    "failed_gate": 1,
    "invalid_input": 2,
    "degraded": 3,
    "error": 4,
    "interrupted": 130,
}


@dataclass
class _Result:
    """Result of the command in progress."""

    command: str
    operation: str
    status: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    artifacts: dict[Path, tuple[str, tuple[int, int] | None]] = field(default_factory=dict)
    errors: list[dict[str, Any]] = field(default_factory=list)
    secrets: set[str] = field(default_factory=set)


_active: ContextVar[_Result | None] = ContextVar("command_result", default=None)


def json_mode() -> bool:
    """Whether the command in progress reports a JSON result."""
    return _active.get() is not None


def add_format(parser: argparse.ArgumentParser) -> None:
    """Add the `--format` option that selects text or JSON output."""
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="output format. json prints one command result document on stdout and all other "
        "output on stderr (default: %(default)s)",
    )


def protect_environment(name: str) -> None:
    """Mark the value of an environment variable as a secret to redact from the result."""
    if (result := _active.get()) is not None and name and (value := os.environ.get(name)):
        result.secrets.add(value)


def set_operation(operation: str) -> None:
    """Set the operation named in the command result."""
    if (result := _active.get()) is not None:
        result.operation = operation


def set_data(data: Mapping[str, Any]) -> None:
    """Add fields to the data of the command result."""
    if (result := _active.get()) is not None:
        result.data.update(data)


def set_status(status: str) -> None:
    """Set the status of the command result."""
    if status not in EXIT_CODES:
        raise ValueError(f"unknown command status {status!r}")
    if (result := _active.get()) is not None:
        result.status = status


def _signature(path: Path) -> tuple[int, int] | None:
    """Modification time and size of a file, or None when the file is missing."""
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


def add_artifact(kind: str, path: str | Path) -> None:
    """Register a file as an artifact of the command result."""
    if (result := _active.get()) is not None:
        resolved = Path(path).expanduser().absolute()
        result.artifacts.setdefault(resolved, (kind, _signature(resolved)))


def record_error(
    code: str,
    message: str,
    *,
    stage: str | None = None,
    engine: str | None = None,
    field: str | None = None,
    context: Mapping[str, Any] | None = None,
) -> None:
    """Add an error to the command result."""
    if (result := _active.get()) is not None:
        row: dict[str, Any] = {"code": code, "message": message, "command": result.command}
        row.update(
            {
                key: value
                for key, value in (("stage", stage), ("engine", engine), ("field", field))
                if value is not None
            }
        )
        if context:
            row["context"] = dict(context)
        result.errors.append(row)


class _RedactedStream:
    """Text stream that redacts each line and keeps the last argument error."""

    def __init__(self, stream: TextIO, redact: Callable[[str], str]) -> None:
        self.stream = stream
        self.redact = redact
        self.pending = ""
        self.argument_error = ""

    def write(self, value: str) -> int:
        """Redact and forward each complete line."""
        self.pending += value
        while "\n" in self.pending:
            line, self.pending = self.pending.split("\n", 1)
            sanitized = self.redact(line)
            if ": error: " in sanitized:
                self.argument_error = sanitized.split(": error: ", 1)[1][:8192]
            self.stream.write(sanitized + "\n")
        return len(value)

    def flush(self) -> None:
        """Forward the pending partial line, redacted."""
        if self.pending:
            self.stream.write(self.redact(self.pending))
            self.pending = ""
        self.stream.flush()

    def isatty(self) -> bool:
        """Whether the stream is a terminal, which it never is."""
        return False


@contextmanager
def _child_stdout(diagnostics: _RedactedStream) -> Iterator[None]:
    """Capture the output of child processes and replay it through the diagnostics stream."""
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as capture:
        saved_stdout, saved_stderr = os.dup(1), os.dup(2)
        original_stream = diagnostics.stream
        progress = None
        try:
            try:
                if original_stream.fileno() == 2:
                    progress = os.fdopen(os.dup(saved_stderr), "w", encoding="utf-8")
                    diagnostics.stream = progress
            except (AttributeError, io.UnsupportedOperation):
                pass
            os.dup2(capture.fileno(), 1)
            os.dup2(capture.fileno(), 2)
            yield
        finally:
            diagnostics.flush()
            os.dup2(saved_stdout, 1)
            os.dup2(saved_stderr, 2)
            os.close(saved_stdout)
            os.close(saved_stderr)
            diagnostics.stream = original_stream
            if progress is not None:
                progress.close()
            capture.seek(0)
            for line in capture:
                diagnostics.write(line)
            diagnostics.flush()


def output_arguments(argv: list[str]) -> tuple[list[str], bool]:
    """Arguments without the `--format` option, and whether JSON output was requested."""
    stripped: list[str] = []
    requested = False
    index = 0
    while index < len(argv):
        value = argv[index]
        if value == "--":
            stripped.extend(argv[index:])
            break
        if value in {"--format=json", "--format=text"}:
            requested = value.endswith("json")
        elif value == "--format" and index + 1 < len(argv) and argv[index + 1] in {"text", "json"}:
            index += 1
            requested = argv[index] == "json"
        else:
            stripped.append(value)
        index += 1
    return stripped, requested


def _exception(exc: BaseException) -> tuple[str, str]:
    """Result status and error code of an exception."""
    if isinstance(exc, KeyboardInterrupt):
        return "interrupted", "stage_cancelled" if hasattr(exc, "stage") else "interrupted"
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) or (
        hasattr(exc, "stage") and "timeout" in type(exc).__name__.lower()
    ):
        return "error", "stage_timeout"
    if isinstance(exc, FileNotFoundError):
        return "invalid_input", "input_missing"
    if isinstance(exc, FileExistsError):
        return "invalid_input", "output_exists"
    if isinstance(exc, PermissionError):
        return "error", "permission_denied"
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return "invalid_input", "invalid_input"
    if isinstance(exc, httpx.HTTPError):
        return "error", "engine_http_error"
    return "error", "operation_failed"


def invoke(
    command: str,
    argv: list[str] | None,
    callback: Callable[[list[str]], int],
    *,
    operation: str = "run",
    capture_child_stdout: bool = True,
) -> int:
    """Run a command and, when JSON output is requested, print its result as one JSON document."""
    arguments, requested = output_arguments(list(sys.argv[1:] if argv is None else argv))
    if not requested:
        return callback(arguments)
    result = _Result(command, operation)
    token = _active.set(result)
    stdout = sys.stdout
    redactor = Redactor()

    def redact(value: str) -> str:
        return redactor.text(value, result.secrets)

    diagnostics = _RedactedStream(sys.stderr, redact)
    try:
        children = _child_stdout(diagnostics) if capture_child_stdout else nullcontext()
        with children, redirect_stdout(diagnostics), redirect_stderr(diagnostics):
            try:
                code = callback(arguments)
                if result.status is None:
                    result.status = {0: "success", 1: "failed_gate", 2: "invalid_input"}.get(
                        code, "error"
                    )
                if code and not result.errors:
                    record_error(result.status, "Operation completed with " + result.status)
            except SystemExit as exc:
                result.status = "success" if exc.code in (None, 0) else "invalid_input"
                if result.status != "success":
                    message = diagnostics.argument_error or "Command arguments failed validation"
                    option = re.search(r"--[a-zA-Z][a-zA-Z0-9-]*", message)
                    record_error(
                        "invalid_arguments",
                        message,
                        stage="arguments",
                        field=option.group() if option is not None else None,
                    )
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                RuntimeError,
                httpx.HTTPError,
                subprocess.SubprocessError,
                KeyboardInterrupt,
            ) as exc:
                result.status, error = _exception(exc)
                record_error(
                    error,
                    str(exc) or result.status,
                    stage=getattr(exc, "stage", result.operation),
                    context=getattr(exc, "context", None),
                )
                print(str(exc) or result.status, file=sys.stderr)
        diagnostics.flush()
        artifacts = []
        for path, (kind, before) in result.artifacts.items():
            after = _signature(path)
            state = (
                "missing"
                if after is None
                else "created"
                if before is None
                else "existing"
                if before == after
                else "updated"
            )
            artifacts.append({"kind": kind, "path": str(path), "state": state})
        exit_code = EXIT_CODES[result.status or "error"]
        payload = versioned(
            COMMAND_RESULT,
            {
                "command": command,
                "operation": result.operation,
                "status": result.status,
                "exit_code": exit_code,
                "data": result.data,
                "artifacts": artifacts,
                "errors": result.errors,
            },
        )

        schemas = {contract.schema for contract in CONTRACTS.values()}

        def identifier(key: str, value: str) -> bool:
            if key == "schema" and value in schemas:
                return True
            return key.endswith(("sha256", "digest", "fingerprint")) and bool(
                re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{40,128}", value)
            )

        redactor.secrets |= result.secrets
        redactor.references(result.data)
        for row in result.errors:
            redactor.references(row.get("context"))

        def clean(value: Any) -> Any:
            return redactor.value(value, identifier)

        payload["data"] = clean(result.data)
        payload["artifacts"] = [{**row, "path": redact(row["path"])} for row in artifacts]
        payload["errors"] = [
            {
                **row,
                "message": redact(row["message"]),
                **({"context": clean(row["context"])} if "context" in row else {}),
            }
            for row in result.errors
        ]
        print(json.dumps(payload, sort_keys=True, allow_nan=False), file=stdout)
        return exit_code
    finally:
        _active.reset(token)
