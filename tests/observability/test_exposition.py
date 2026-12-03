"""Tests for writing and parsing the Prometheus text exposition."""

from __future__ import annotations

import pytest

from narwhal.observability.metrics.exposition import (
    Histogram,
    Sample,
    metric_lines,
    parse,
    render_histograms,
    values,
)


def test_metric_lines_write_help_type_and_one_line_per_sample():
    lines = metric_lines("narwhal_x", "Help", "gauge", [({}, 1), ({"iid": "e0"}, 2.5)])

    assert lines == [
        "# HELP narwhal_x Help",
        "# TYPE narwhal_x gauge",
        "narwhal_x 1",
        'narwhal_x{iid="e0"} 2.5',
    ]


@pytest.mark.parametrize(
    "value",
    ["back\\slash", 'a "quoted" word', "two\nlines", "comma, and = sign"],
    ids=["backslash", "quote", "newline", "comma-equals"],
)
def test_a_label_value_survives_writing_and_parsing(value):
    text = "\n".join(metric_lines("narwhal_x", "Help", "gauge", [({"v": value, "k": "z"}, 3)]))

    assert parse(text) == [Sample("narwhal_x", {"v": value, "k": "z"}, 3.0)]


@pytest.mark.parametrize(
    ("line", "sample"),
    [
        ("up 1 1700000000000", Sample("up", {}, 1.0)),
        ('up{a="b"} 0 -5', Sample("up", {"a": "b"}, 0.0)),
        ('req_total{a="b"} 7 # {trace_id="t"} 1.0', Sample("req_total", {"a": "b"}, 7.0)),
        ("  ns:sub_metric   +Inf  ", Sample("ns:sub_metric", {}, float("inf"))),
        ("x{} 2", Sample("x", {}, 2.0)),
    ],
    ids=["timestamp", "negative-timestamp", "exemplar", "padded-infinity", "empty-labels"],
)
def test_parse_reads_one_sample_line(line, sample):
    assert parse(line) == [sample]


@pytest.mark.parametrize(
    "line",
    ["# HELP up Help", "", "up", "up one", '{a="b"} 1', "up{a=b} 1", 'up{a="b" c="d"} 1'],
    ids=["comment", "blank", "no-value", "text-value", "no-name", "bare-label", "no-comma"],
)
def test_parse_skips_a_line_it_cannot_read(line):
    assert parse(f"{line}\nup 1") == [Sample("up", {}, 1.0)]


def test_values_returns_the_samples_whose_labels_include_every_wanted_label():
    samples = parse('m{a="1",b="x"} 1\nm{a="1",b="y"} 2\nm{a="2"} 3\nother{a="1"} 4')

    assert values(samples, "m") == [1, 2, 3]
    assert values(samples, "m", {"a": "1"}) == [1, 2]
    assert values(samples, "m", {"a": "1", "b": "y"}) == [2]
    assert values(samples, "missing") == []


def test_a_histogram_counts_each_observation_in_every_bucket_at_or_above_it():
    histogram = Histogram((1.0, 2.0, 5.0))
    for value in (0.5, 1.0, 3.0, 9.0):
        histogram.observe(value)

    samples = parse("\n".join(histogram.render("lat", "Latency")))

    assert [s.value for s in samples if s.name == "lat_bucket"] == [2, 2, 3, 4]
    assert values(samples, "lat_bucket", {"le": "+Inf"}) == [4]
    assert values(samples, "lat_sum") == [13.5]
    assert values(samples, "lat_count") == [4]


def test_render_histograms_writes_one_family_header_over_every_series():
    series = [
        Histogram((1.0,), labels={"stage": "admission"}),
        Histogram((1.0,), labels={"stage": "decode"}),
    ]
    series[1].observe(0.5)

    lines = render_histograms("wait", "Wait", series)
    samples = parse("\n".join(lines))

    assert [line for line in lines if line.startswith("#")] == [
        "# HELP wait Wait",
        "# TYPE wait histogram",
    ]
    assert values(samples, "wait_count", {"stage": "admission"}) == [0]
    assert values(samples, "wait_count", {"stage": "decode"}) == [1]
