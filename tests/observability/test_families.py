"""Test the metric families Narwhal builds, serves and reads with `prometheus-client`."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from narwhal.observability.metrics.families import (
    CONTENT_TYPE,
    add_metrics_route,
    counter,
    gauge,
    registry,
    samples,
    text,
    values,
)


def test_a_registry_writes_help_type_and_one_line_per_sample():
    found = registry(lambda: [gauge("narwhal_x", "Help", [({}, 1), ({"iid": "e0"}, 2.5)])])

    assert text(found).decode().splitlines() == [
        "# HELP narwhal_x Help",
        "# TYPE narwhal_x gauge",
        "narwhal_x 1.0",
        'narwhal_x{iid="e0"} 2.5',
    ]


def test_a_family_without_samples_keeps_its_help_and_type():
    found = registry(lambda: [counter("narwhal_x_total", "Help", [])])

    assert text(found).decode().splitlines() == [
        "# HELP narwhal_x_total Help",
        "# TYPE narwhal_x_total counter",
    ]


def test_a_counter_refuses_a_name_the_library_would_extend():
    with pytest.raises(ValueError, match="narwhal_x"):
        counter("narwhal_x", "Help", [({}, 1)])


@pytest.mark.parametrize(
    "value",
    ["back\\slash", 'a "quoted" word', "two\nlines", "comma, and = sign"],
    ids=["backslash", "quote", "newline", "comma-equals"],
)
def test_a_label_value_survives_writing_and_reading(value):
    found = registry(lambda: [gauge("narwhal_x", "Help", [({"v": value, "k": "z"}, 3)])])

    (sample,) = samples(text(found).decode())

    assert (sample.name, sample.labels, sample.value) == ("narwhal_x", {"v": value, "k": "z"}, 3)


@pytest.mark.parametrize(
    "line",
    ["# HELP up Help", "", "up", "up one", '{a="b"} 1', "up{a=b} 1", 'up{a="b" c="d"} 1'],
    ids=["comment", "blank", "no-value", "text-value", "no-name", "bare-label", "no-comma"],
)
def test_samples_skip_a_line_the_parser_refuses(line):
    found = samples(f"{line}\nup 1 1700000000000")

    assert [(sample.name, sample.value) for sample in found] == [("up", 1.0)]
    assert isinstance(found[0].value, float)


def test_values_keep_the_samples_that_carry_every_wanted_label():
    found = samples('a{x="1",y="2"} 5\na{x="1",y="3"} 6\na{x="2"} 7\nb{x="1"} 8')

    assert values(found, "a") == [5, 6, 7]
    assert values(found, "a", {"x": "1"}) == [5, 6]
    assert values(found, "a", {"x": "1", "y": "3"}) == [6]
    assert values(found, "c") == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("accept", "content_type", "counter_type"),
    [
        (None, CONTENT_TYPE, "# TYPE narwhal_x_total counter"),
        ("application/openmetrics-text;version=1.0.0", "application/openmetrics-text", "# EOF"),
    ],
    ids=["text", "openmetrics"],
)
async def test_the_metrics_route_answers_get_metrics_in_the_format_the_scrape_accepts(
    accept, content_type, counter_type
):
    async def collect():
        return [counter("narwhal_x_total", "Help", [({}, 1)])]

    app = FastAPI()
    add_metrics_route(app, collect)
    headers = {"accept": accept} if accept else {}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://m") as client:
        response = await client.get("/metrics", headers=headers)
        posted = await client.post("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith(content_type)
    assert counter_type in response.text
    assert "narwhal_x_total 1.0" in response.text
    assert posted.status_code == 405
