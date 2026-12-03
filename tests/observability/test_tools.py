"""Tests for the progress metrics of a tool and their listener."""

from __future__ import annotations

import http.client
import socket

import pytest

from narwhal.observability.metrics.families import values
from narwhal.observability.tools import (
    METRICS_URL_ENV,
    ToolActivity,
    listen_address,
    serve_tool_metrics,
)


def series(activity: ToolActivity) -> list:
    """Samples rendered by an activity."""
    return [sample for family in activity.render() for sample in family.samples]


def test_an_activity_reports_its_operation_engines_and_progress():
    activity = ToolActivity("preflight")
    activity.use(["e1", "e0"])
    activity.plan(4)
    activity.advance()
    activity.advance(2)

    samples = series(activity)

    assert values(samples, "narwhal_tool_operation", {"operation": "preflight"}) == [1]
    engines = [s.labels["iid"] for s in samples if s.name == "narwhal_tool_engine_in_use"]
    assert engines == ["e0", "e1"]
    assert values(samples, "narwhal_tool_steps_completed") == [3]
    assert values(samples, "narwhal_tool_steps_total") == [4]


def test_completed_steps_never_exceed_the_planned_total():
    activity = ToolActivity("profiling")
    activity.plan(2)
    activity.advance(5)

    assert values(series(activity), "narwhal_tool_steps_completed") == [2]


def test_a_shared_count_reports_progress_until_it_is_frozen():
    done = [1]
    activity = ToolActivity("calibration")
    activity.plan(10, count=lambda: done[0])

    done[0] = 4
    reading = values(series(activity), "narwhal_tool_steps_completed")
    activity.freeze()
    done[0] = 9

    assert reading == [4]
    assert values(series(activity), "narwhal_tool_steps_completed") == [4]


@pytest.mark.parametrize("error", [OSError, EOFError])
def test_a_shared_count_whose_manager_stopped_reports_the_local_count(error):
    def stopped() -> int:
        raise error

    activity = ToolActivity("calibration")
    activity.plan(10, count=stopped)
    activity.advance(3)

    assert values(series(activity), "narwhal_tool_steps_completed") == [3]


@pytest.mark.parametrize(
    ("url", "address"),
    [
        ("http://127.0.0.1:18030", ("127.0.0.1", 18030)),
        ("http://metrics.local:9100/", ("metrics.local", 9100)),
        ("http://[::1]:18030", ("::1", 18030)),
    ],
    ids=["ipv4", "host-name", "ipv6"],
)
def test_listen_address_reads_the_host_and_port(url, address):
    assert listen_address(url) == address


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:18030",
        "http://127.0.0.1",
        "http://u:p@127.0.0.1:18030",
        "http://127.0.0.1:18030/metrics",
        "http://127.0.0.1:port",
    ],
    ids=["https", "no-port", "credentials", "path", "bad-port"],
)
def test_listen_address_rejects_a_url_that_is_not_an_http_origin(url):
    with pytest.raises(ValueError, match=METRICS_URL_ENV):
        listen_address(url)


@pytest.mark.parametrize("url", [None, ""], ids=["none", "empty"])
def test_no_metrics_url_serves_nothing(url):
    with serve_tool_metrics(ToolActivity("preflight"), url):
        pass


def test_an_occupied_metrics_port_warns_and_lets_the_operation_run(capsys):
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        url = f"http://127.0.0.1:{holder.getsockname()[1]}"

        with serve_tool_metrics(ToolActivity("preflight"), url):
            ran = True

    assert ran
    assert f"cannot listen on {url}" in capsys.readouterr().err


def test_the_endpoint_exports_the_families_of_the_tool(metric_series):
    activity = ToolActivity("preflight")
    activity.use(["e0"])
    activity.plan(4)
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]

    with serve_tool_metrics(activity, f"http://127.0.0.1:{port}"):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("GET", "/metrics")
        text = connection.getresponse().read().decode()
        connection.request("GET", "/other")
        other = connection.getresponse()
        other.read()
        connection.close()

    found, expected = metric_series("tool", text)

    assert found == expected
    assert other.status == 404
    assert all(family["series"] for family in found.values())
