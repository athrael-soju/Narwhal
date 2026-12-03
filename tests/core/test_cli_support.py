"""Tests for the arguments and failure reporting shared by the commands."""

from __future__ import annotations

import argparse
import subprocess

import httpx
import pytest

from narwhal.cli_support import (
    add_tool_metrics_argument,
    failure,
    positive_seconds,
    tool_metrics_url,
)

METRICS_URL_ENV = "NARWHAL_TOOL_METRICS_URL"


@pytest.mark.parametrize(("value", "seconds"), [("0.25", 0.25), ("9999999", 9999999.0)])
def test_positive_seconds_accepts_a_positive_finite_number(value, seconds):
    assert positive_seconds(value) == seconds


@pytest.mark.parametrize("value", ["soon", "0", "-1", "nan", "inf", "10000000"])
def test_positive_seconds_rejects_anything_else(value):
    with pytest.raises(argparse.ArgumentTypeError, match="seconds"):
        positive_seconds(value)


@pytest.fixture
def parser():
    """Parser with the `--metrics-url` option."""
    parser = argparse.ArgumentParser(prog="narwhal-test")
    add_tool_metrics_argument(parser)
    return parser


@pytest.mark.parametrize(
    ("option", "environment", "expected"),
    [
        ("http://127.0.0.1:9400", "http://0.0.0.0:9500", "http://127.0.0.1:9400"),
        (None, "http://0.0.0.0:9500", "http://0.0.0.0:9500"),
        (None, "", None),
    ],
    ids=["option-wins", "environment", "unset"],
)
def test_tool_metrics_url_prefers_the_option_over_the_environment(
    parser, monkeypatch, option, environment, expected
):
    monkeypatch.setenv(METRICS_URL_ENV, environment)
    args = parser.parse_args([] if option is None else ["--metrics-url", option])

    assert tool_metrics_url(parser, args.metrics_url) == expected


@pytest.mark.parametrize(
    ("option", "environment", "source"),
    [
        ("https://127.0.0.1:9400", "", "--metrics-url"),
        (None, "http://host:9400/metrics", METRICS_URL_ENV),
        (None, "http://host:port", METRICS_URL_ENV),
    ],
    ids=["https-option", "path-in-environment", "bad-port-in-environment"],
)
def test_tool_metrics_url_rejects_a_url_that_is_not_an_origin_naming_its_source(
    parser, monkeypatch, capsys, option, environment, source
):
    monkeypatch.setenv(METRICS_URL_ENV, environment)

    with pytest.raises(SystemExit) as excinfo:
        tool_metrics_url(parser, option)

    assert excinfo.value.code == 2
    assert source in capsys.readouterr().err


def request_error() -> httpx.HTTPError:
    """Read timeout of a GET to the health route of an engine."""
    request = httpx.Request("GET", "http://e0:8000/health")
    return httpx.ReadTimeout("", request=request)


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (ValueError("bad fleet"), "bad fleet"),
        (TimeoutError(), "TimeoutError"),
        (request_error(), "GET http://e0:8000/health: ReadTimeout"),
        (httpx.ConnectError("refused"), "refused"),
        (subprocess.TimeoutExpired(["ssh", "host"], 5), "ssh timed out after 5 seconds"),
        (subprocess.TimeoutExpired("docker ps", 2), "docker ps timed out after 2 seconds"),
    ],
    ids=[
        "message",
        "type-name",
        "http-request",
        "http-no-request",
        "argv-timeout",
        "shell-timeout",
    ],
)
def test_failure_prints_one_line_naming_the_command_operation_and_cause(capsys, error, detail):
    assert failure("narwhal-test", "load fleet", error, 2) == 2
    assert capsys.readouterr().err == f"narwhal-test: load fleet: {detail}\n"
