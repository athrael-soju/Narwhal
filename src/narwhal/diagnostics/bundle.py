"""Collection of router snapshots and run artifacts into a redacted diagnostic bundle."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import math
import os
import re
import stat
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from narwhal.files import write_private

from .. import redaction
from ..contracts import DIAGNOSTIC_BUNDLE, versioned
from ..observability.journal import journal_files
from ..provenance import source_digest, version
from ..runtime.control_token import headers as token_headers
from ..runtime.control_token import read_token

SNAPSHOTS = (
    ("health", "/health"),
    ("ready", "/ready"),
    ("state", "/narwhal/state"),
    ("lifecycle", "/narwhal/lifecycle"),
    ("metrics", "/metrics"),
)
DIAGNOSTIC_HEADERS = {"x-narwhal-diagnostic": "true"}
DESCRIPTION = "Collect router snapshots and run files into a redacted diagnostic bundle."
COLLECT_DESCRIPTION = (
    "Save the router's /health, /ready, /narwhal/state, /narwhal/lifecycle and /metrics responses "
    "and the selected files, redacted, in a new bundle directory with a manifest. The router "
    "reads need the control token in NARWHAL_ROUTER_TOKEN. The bundle omits credential "
    "files."
)
_REQUEST_FILES = {"journal.jsonl", "journal.jsonl.1", "completion.json"}
_REQUEST_KEY = re.compile(
    r"^(?:messages|prompt|content|completion|request_body|response_body|text|input|output)$",
    re.I,
)
_SENSITIVE_TEXT = re.compile(
    r"(?i)(?:[\"']?(?:[\w-]*[_-])?(?:password[s]?|passwd|secret|token|api[_-]?key|"
    r"authorization|private[_-]?key|credential[s]?|access[_-]?key|engine[_-]?key)[\"']?"
    r"\s*[:=]\s*)"
)
_BASIC = re.compile(r"(?i)\b(basic\s+)[^\s\"']+")
_REQUEST_TEXT = re.compile(
    r"(?i)(?:\b(?:messages|prompt|content|completion|request_body|response_body|text|input|"
    r"output)[\"']?\s*[:=]\s*)"
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Redactor(redaction.Redactor):
    """Redactor for bundle sources that also hides request content unless the bundle includes it."""

    every_env_reference = True
    every_field_type = True

    def __init__(self, include_request_content: bool) -> None:
        super().__init__()
        self.include_request_content = include_request_content

    def text(self, value: str, extra: Iterable[str] = ()) -> str:
        """Text with its credentials and request content redacted."""
        if match := _SENSITIVE_TEXT.search(value):
            value = value[: match.start()] + redaction.REDACTED
        if not self.include_request_content and (match := _REQUEST_TEXT.search(value)):
            value = value[: match.start()] + redaction.REDACTED
        return _BASIC.sub(r"\1" + redaction.REDACTED, super().text(value, extra))

    def value(self, value: Any, keep: Callable[[str, str], bool] | None = None) -> Any:
        """JSON value with its credentials and request fields redacted."""
        if isinstance(value, dict) and not self.include_request_content:
            value = {
                key: redaction.REDACTED
                if _REQUEST_KEY.fullmatch(str(key)) and not str(key).endswith("_env")
                else item
                for key, item in value.items()
            }
        return super().value(value, keep)

    def body(self, data: bytes) -> bytes:
        """Redacted bytes of a source that holds JSON, JSON lines or plain text."""
        text = data.decode("utf-8", errors="replace")
        try:
            value = json.loads(text)
        except ValueError:
            rows = []
            for line in text.splitlines():
                try:
                    rows.append(json.dumps(self.value(json.loads(line)), ensure_ascii=False))
                except ValueError:
                    matches = [_SENSITIVE_TEXT.search(line)]
                    if not self.include_request_content:
                        matches.append(_REQUEST_TEXT.search(line))
                    sensitive = [match.start() for match in matches if match is not None]
                    if sensitive:
                        rows.append(self.text(line[: min(sensitive)]) + redaction.REDACTED)
                        break
                    rows.append(self.text(line))
            return ("\n".join(rows) + ("\n" if text.endswith("\n") else "")).encode()
        self.references(value)
        return (json.dumps(self.value(value), indent=2, ensure_ascii=False) + "\n").encode()


def _credential_file(path: Path) -> bool:
    return (
        path.stem.endswith("-secrets")
        or path.name == ".env"
        or path.name.startswith(".env.")
        or path.suffix.lower() in {".env", ".pem", ".key", ".p12", ".pfx"}
        or path.name
        in {
            "id_rsa",
            "id_ed25519",
            "authorized_keys",
            "credentials",
            "credentials.json",
            "credential.json",
        }
    )


@dataclass
class _Read:
    data: bytes
    truncated: bool
    mtime_ns: int


def _read(path: Path, maximum: int, deadline: float) -> _Read:
    """Read a regular file up to a byte limit, following no symbolic link in its path."""
    with contextlib.ExitStack() as stack:
        parent = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, parent)
        parts = path.absolute().parts[1:]
        for part in parts[:-1]:
            parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
        descriptor = os.open(
            parts[-1] if parts else ".",
            os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
            dir_fd=parent,
        )
        with os.fdopen(descriptor, "rb") as source:
            metadata = os.fstat(source.fileno())
            if not stat.S_ISREG(metadata.st_mode):
                raise ValueError("artifact must be a regular file")
            chunks = bytearray()
            while len(chunks) <= maximum:
                if time.monotonic() >= deadline:
                    raise TimeoutError("artifact collection deadline expired")
                chunk = source.read(min(65536, maximum + 1 - len(chunks)))
                if not chunk:
                    return _Read(bytes(chunks), False, metadata.st_mtime_ns)
                chunks.extend(chunk)
            return _Read(bytes(chunks[:maximum]), True, metadata.st_mtime_ns)


def _selected(run: Path, include_request_content: bool) -> list[Path]:
    """Files of a run directory that belong in the bundle."""
    names = ["fleet.json", "profiles.json", "teardown.json", "router-state.json"]
    files = [run / name for name in names if (run / name).exists()]
    for pattern in (
        "*.log",
        "*.stdout",
        "*.stderr",
        "*.command.json",
        "*.stage.json",
        "engine-*/*.json",
        "engine-*/*.log",
        "engine-*/*.stdout",
        "engine-*/*.stderr",
        "verify-*/*.json",
        "verify-*/*.log",
        "verify-*/*.stdout",
        "verify-*/*.stderr",
        "deployment-status.json",
        *(
            record + pattern
            for record in ("", "launch/")
            for pattern in (
                "run.json",
                "stages/**/*.json",
                "stages/**/*.log",
                "stages/**/*.stdout",
                "stages/**/*.stderr",
            )
        ),
    ):
        files.extend(sorted(run.glob(pattern)))
    if include_request_content:
        files.extend(journal_files(run / "journal.jsonl"))
    return [path for path in files if include_request_content or path.name not in _REQUEST_FILES]


async def collect(
    router: str,
    output: Path,
    *,
    fleet: Path | None = None,
    instance: Path | None = None,
    run: Path | None = None,
    artifacts: tuple[Path, ...] = (),
    source_timeout: float = 5.0,
    timeout: float = 30.0,
    max_source_bytes: int = 8 * 1024 * 1024,
    include_request_content: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
    token: str = "",
) -> dict[str, Any]:
    """Collect router snapshots and artifacts into a new private bundle and return its manifest."""
    parsed = urlsplit(router)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("--router requires an absolute HTTP or HTTPS URL")
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        raise ValueError("--router port must be between 1 and 65535")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("--router accepts a base URL with host, port and optional path")
    for name, value in (("--source-timeout", source_timeout), ("--timeout", timeout)):
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} must be finite and positive")
    if max_source_bytes < 1:
        raise ValueError("--max-source-bytes must be positive")
    if instance is not None and run is not None:
        raise ValueError("choose --instance or --run")
    started = time.monotonic()
    deadline = started + timeout
    redactor = Redactor(include_request_content)
    output.mkdir(mode=0o700, parents=False, exist_ok=False)
    manifest: dict[str, Any] = versioned(
        DIAGNOSTIC_BUNDLE,
        {
            "started_at": _now(),
            "package": {
                "name": "narwhal-inference",
                "version": version(),
                "source": source_digest(),
            },
            "policy": {
                "include_request_content": include_request_content,
                "credential_files": "excluded",
                "max_source_bytes": max_source_bytes,
                "source_timeout_s": source_timeout,
                "overall_timeout_s": timeout,
            },
            "sources": [],
        },
    )
    sources: list[Path] = [fleet] if fleet is not None else []
    if instance is not None:
        sources.extend(
            instance / name for name in ("instance.json", "lifecycle.json", "fleet.json")
        )
        try:
            state = _read(instance / "lifecycle.json", max_source_bytes, deadline)
            if state.truncated:
                raise ValueError("instance lifecycle state exceeds the source byte limit")
            value = json.loads(state.data)
            if not isinstance(value, dict):
                raise ValueError("instance lifecycle state must be a JSON object")
            selected = value.get("run")
            if selected:
                candidate = Path(selected).absolute()
                if not candidate.resolve().is_relative_to(instance.resolve()):
                    raise ValueError("instance run must belong to the selected instance directory")
                run = candidate
        except (OSError, ValueError, TypeError) as exc:
            manifest["sources"].append(
                {
                    "source": str(instance / "lifecycle.json"),
                    "kind": "selection",
                    "status": "error",
                    "error": redactor.text(str(exc)),
                    "collected_at": _now(),
                }
            )
    if run is not None:
        sources.extend(_selected(run, include_request_content))
        if not run.is_dir():
            sources.append(run)
    sources.extend(artifacts)
    sources = list(dict.fromkeys(sources))
    for path in sources:
        if path.suffix == ".json" and not path.is_symlink() and not _credential_file(path):
            try:
                result = _read(
                    path, max_source_bytes, min(deadline, time.monotonic() + source_timeout)
                )
                if not result.truncated:
                    redactor.references(json.loads(result.data))
            except (OSError, ValueError):
                pass

    def save(row: dict[str, Any], body: bytes, suffix: str) -> None:
        name = f"{len(manifest['sources']):04d}-{suffix}"
        exported = redactor.body(body)
        try:
            write_private(output / name, exported)
        except OSError as exc:
            row.update(status="write_error", error=redactor.text(str(exc)))
        else:
            row.update(file=name, bytes=len(exported), sha256=hashlib.sha256(exported).hexdigest())

    for path in sources:
        row: dict[str, Any] = {
            "source": redactor.text(str(path.absolute())),
            "kind": "artifact",
            "collected_at": _now(),
        }
        if _credential_file(path) or (path.name in _REQUEST_FILES and not include_request_content):
            row.update(status="excluded", error="artifact excluded by the bundle inclusion policy")
        elif time.monotonic() >= deadline:
            row.update(status="timeout", error="overall collection deadline expired")
        else:
            try:
                result = _read(
                    path, max_source_bytes, min(deadline, time.monotonic() + source_timeout)
                )
                row.update(
                    status="truncated" if result.truncated else "ok",
                    source_mtime_ns=result.mtime_ns,
                    source_bytes=len(result.data),
                )
                if not result.truncated:
                    row["source_sha256"] = hashlib.sha256(result.data).hexdigest()
                save(
                    row, result.data, "artifact.json" if path.suffix == ".json" else "artifact.txt"
                )
            except (OSError, ValueError) as exc:
                row.update(
                    status="timeout" if isinstance(exc, TimeoutError) else "error",
                    error=redactor.text(str(exc)),
                )
        manifest["sources"].append(row)

    async with httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        follow_redirects=False,
        headers={**DIAGNOSTIC_HEADERS, **(token_headers(token) if token else {})},
    ) as client:
        for name, endpoint in SNAPSHOTS:
            url = router.rstrip("/") + endpoint
            row = {"source": redactor.text(url), "kind": "http", "collected_at": _now()}
            body = bytearray()
            remaining = min(source_timeout, deadline - time.monotonic())
            if remaining <= 0:
                row.update(status="timeout", error="overall collection deadline expired")
            else:
                try:
                    async with (
                        asyncio.timeout(remaining),
                        client.stream("GET", url, timeout=remaining) as response,
                    ):
                        row.update(
                            http_status=response.status_code,
                            content_type=redactor.text(response.headers.get("content-type", "")),
                            status="ok" if response.is_success else "http_error",
                        )
                        async for chunk in response.aiter_bytes():
                            available = max_source_bytes - len(body)
                            body.extend(chunk[:available])
                            if len(chunk) > available:
                                row.update(status="truncated", error="source byte limit reached")
                                break
                except (TimeoutError, httpx.HTTPError) as exc:
                    row.update(
                        status="timeout"
                        if isinstance(exc, (TimeoutError, httpx.TimeoutException))
                        else "error",
                        error=redactor.text(str(exc)) or "source collection deadline expired",
                    )
                row["source_bytes"] = len(body)
                if body or "http_status" in row:
                    save(row, bytes(body), f"{name}.txt" if name == "metrics" else f"{name}.json")
            manifest["sources"].append(row)
    manifest.update(
        status="success"
        if all(row["status"] == "ok" for row in manifest["sources"])
        else "partial",
        finished_at=_now(),
        elapsed_s=time.monotonic() - started,
    )
    for row in manifest["sources"]:
        for key in ("source", "error", "content_type"):
            if key in row:
                row[key] = redactor.text(row[key])
    write_private(output / "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode())
    return manifest


def add_commands(commands: Any) -> None:
    """Add the `diagnostics collect` command to the command parser."""
    diagnostic = commands.add_parser(
        "diagnostics",
        help=DESCRIPTION.removesuffix("."),
        description=DESCRIPTION,
    )
    actions = diagnostic.add_subparsers(dest="action", required=True)
    collect_parser = actions.add_parser(
        "collect",
        help=COLLECT_DESCRIPTION,
        description=COLLECT_DESCRIPTION,
    )
    from ..command_results import add_format

    add_format(collect_parser)
    collect_parser.add_argument(
        "--router", required=True, help="base URL of the router, with the http or https scheme"
    )
    collect_parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="bundle directory to create. Its parent directory must exist",
    )
    collect_parser.add_argument("--fleet", type=Path, help="fleet file to copy into the bundle")
    selection = collect_parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--instance",
        type=Path,
        help="run directory of a local fleet, such as runs/dev. The bundle includes its "
        "instance.json, lifecycle.json and fleet.json, and the files of the run in "
        "lifecycle.json",
    )
    selection.add_argument(
        "--run",
        type=Path,
        help="run directory whose logs, stage records and engine files go into the bundle",
    )
    collect_parser.add_argument(
        "--artifact",
        type=Path,
        action="append",
        default=[],
        help="additional regular file to copy. Repeat the option for each file",
    )
    collect_parser.add_argument(
        "--include-request-content",
        action="store_true",
        help="include journal.jsonl, journal.jsonl.1, completion.json and the request and response "
        "fields that redaction otherwise removes",
    )
    collect_parser.add_argument(
        "--source-timeout",
        type=float,
        default=5.0,
        help="seconds allowed for each source (default: %(default)s)",
    )
    collect_parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="seconds allowed for the whole collection (default: %(default)s)",
    )
    collect_parser.add_argument(
        "--max-source-bytes",
        type=int,
        default=8 * 1024 * 1024,
        help="byte limit of each source. The bundle keeps the first bytes of a longer source "
        "(default: %(default)s)",
    )


def run(args: argparse.Namespace) -> int:
    """Run `diagnostics collect` and return its exit status."""
    from .. import command_results

    command_results.set_operation("diagnostics collect")
    command_results.add_artifact("diagnostic_manifest", args.out / "manifest.json")
    try:
        token = read_token()
        manifest = asyncio.run(
            collect(
                args.router,
                args.out,
                fleet=args.fleet,
                instance=args.instance,
                run=args.run,
                artifacts=tuple(args.artifact),
                source_timeout=args.source_timeout,
                timeout=args.timeout,
                max_source_bytes=args.max_source_bytes,
                include_request_content=args.include_request_content,
                token=token,
            )
        )
    except (OSError, ValueError) as exc:
        if command_results.json_mode():
            raise
        print(Redactor(False).text(str(exc)), file=sys.stderr)
        return 2 if isinstance(exc, (ValueError, FileExistsError, FileNotFoundError)) else 4
    command_results.set_data(
        {
            "bundle": str(args.out),
            "manifest": str(args.out / "manifest.json"),
            "collection_status": manifest["status"],
            "sources": len(manifest["sources"]),
        }
    )
    if manifest["status"] == "partial":
        command_results.set_status("degraded")
        command_results.record_error(
            "collection_partial",
            "Inspect manifest.json for each source's collection outcome",
            stage="collection",
        )
    if not command_results.json_mode():
        print(json.dumps({"status": manifest["status"], "bundle": str(args.out)}, indent=2))
    return 3 if manifest["status"] == "partial" else 0
