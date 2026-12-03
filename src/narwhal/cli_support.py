"""Arguments and failure reporting shared by the Narwhal commands."""

from __future__ import annotations

import argparse
import math
import os
import subprocess
import sys
from importlib import metadata

import httpx

from . import provenance
from .observability.tools import METRICS_URL_ENV, listen_address


def add_version_argument(parser: argparse.ArgumentParser) -> None:
    """Add the `--version` option that prints the installed distribution version."""
    try:
        version = provenance.installed_version() + provenance.install_commit()
    except metadata.PackageNotFoundError:
        version = "unknown (distribution metadata unavailable)"
    parser.add_argument(
        "--version",
        action="version",
        version=f"narwhal-inference {version}",
        help="print this environment's Narwhal distribution version and exit",
    )


def positive_seconds(value: str) -> float:
    """Positive number of seconds parsed from a command-line value."""
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Use a number of seconds") from None
    if not (math.isfinite(seconds) and 0 < seconds < 10**7):
        raise argparse.ArgumentTypeError("Use a positive number of seconds")
    return seconds


def add_tool_metrics_argument(parser: argparse.ArgumentParser) -> None:
    """Add the `--metrics-url` option of a tool that serves its progress as metrics."""
    parser.add_argument(
        "--metrics-url",
        help="serve the operation, its engines and its progress at URL/metrics, where URL is "
        f"http://host:port, while the operation runs (default: ${METRICS_URL_ENV}, else no "
        "endpoint)",
    )


def tool_metrics_url(parser: argparse.ArgumentParser, url: str | None) -> str | None:
    """Metrics URL of a tool, from the option or the environment, checked as a listen address."""
    source = "--metrics-url"
    if url is None:
        url, source = os.environ.get(METRICS_URL_ENV) or None, METRICS_URL_ENV
    if url:
        try:
            listen_address(url, source)
        except ValueError as exc:
            parser.error(str(exc))
    return url


def failure(command: str, operation: str, error: Exception, status: int) -> int:
    """Print the failure of a command to stderr and return the exit status."""
    detail = str(error) or type(error).__name__
    if isinstance(error, httpx.HTTPError):
        try:
            request = error.request
        except RuntimeError:
            pass
        else:
            detail = f"{request.method} {request.url}: {detail}"
    elif isinstance(error, subprocess.TimeoutExpired):
        executable = error.cmd[0] if isinstance(error.cmd, (list, tuple)) else error.cmd
        detail = f"{executable} timed out after {error.timeout} seconds"
    print(f"{command}: {operation}: {detail}", file=sys.stderr)
    return status
