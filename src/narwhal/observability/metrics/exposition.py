"""Prometheus text exposition: histograms, metric lines and a sample parser."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_SLO_FRACTIONS = (0.025, 0.05, 0.1, 0.2, 0.35, 0.5, 0.7, 1.0, 1.5, 3.0, 10.0)


def buckets_for(slo_s: float) -> tuple[float, ...]:
    """Histogram bucket edges at fixed fractions of an SLO target."""
    return tuple(round(f * slo_s, 6) for f in _SLO_FRACTIONS)


def slo_label(slo_s: float) -> str:
    """Value of the slo label for an SLO target."""
    return f"{slo_s:g}"


@dataclass
class Histogram:
    """Cumulative Prometheus histogram with fixed bucket edges."""

    buckets: tuple[float, ...]
    counts: list[int] = field(default_factory=list)
    total: float = 0.0
    n: int = 0
    labels: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.counts:
            self.counts = [0] * len(self.buckets)

    def observe(self, value: float) -> None:
        """Count one value in every bucket at or above it."""
        self.total += value
        self.n += 1
        for i, edge in enumerate(self.buckets):
            if value <= edge:
                self.counts[i] += 1

    def render(self, name: str, help_text: str) -> list[str]:
        """Exposition lines of the histogram under its HELP and TYPE header."""
        return [f"# HELP {name} {help_text}", f"# TYPE {name} histogram", *self.samples(name)]

    def samples(self, name: str) -> list[str]:
        """Bucket, sum and count lines of the histogram."""
        out: list[str] = []
        prefix = "".join(f'{k}="{escape(v)}",' for k, v in self.labels.items())
        series = "{" + prefix[:-1] + "}" if prefix else ""
        for edge, count in zip(self.buckets, self.counts, strict=True):
            out.append(f'{name}_bucket{{{prefix}le="{edge}"}} {count}')
        out.append(f'{name}_bucket{{{prefix}le="+Inf"}} {self.n}')
        out.append(f"{name}_sum{series} {self.total}")
        out.append(f"{name}_count{series} {self.n}")
        return out


def render_histograms(name: str, help_text: str, series: Sequence[Histogram]) -> list[str]:
    """Exposition lines of several histogram series under one HELP and TYPE header."""
    out = [f"# HELP {name} {help_text}", f"# TYPE {name} histogram"]
    for histogram in series:
        out += histogram.samples(name)
    return out


def slo_histogram(slo_s: float) -> Histogram:
    """Empty histogram with the buckets and the slo label of an SLO target."""
    return Histogram(buckets_for(slo_s), labels={"slo": slo_label(slo_s)})


def metric_lines(
    name: str,
    help_text: str,
    kind: str,
    samples: Sequence[tuple[Mapping[str, str], float | int | str]],
) -> list[str]:
    """Exposition lines of one metric family, with one line for each sample."""
    out = [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"]
    out += [f"{name}{label_text(labels)} {value}" for labels, value in samples]
    return out


def escape(value: str) -> str:
    """Label value escaped for the exposition format."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def label_text(labels: Mapping[str, str]) -> str:
    """Label set in exposition syntax."""
    if not labels:
        return ""
    return "{" + ",".join(f'{k}="{escape(v)}"' for k, v in labels.items()) + "}"


@dataclass(frozen=True)
class Sample:
    """One sample parsed from exposition text."""

    name: str
    labels: Mapping[str, str]
    value: float


_SAMPLE = re.compile(
    r"([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*?)\})?\s+(\S+)(?:\s+-?[0-9]+)?(?:\s*#\s*\{.*)?"
)
_LABEL = re.compile(r'\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"((?:[^"\\]|\\.)*)"\s*(?:,|$)')
_UNESCAPE = re.compile(r"\\(.)")


def _labels(text: str) -> dict[str, str] | None:
    """Labels parsed from the text between the braces, or None when the text is malformed."""
    found: dict[str, str] = {}
    at = 0
    while at < len(text):
        match = _LABEL.match(text, at)
        if match is None or match.end() == at:
            return None
        found[match[1]] = _UNESCAPE.sub(lambda m: "\n" if m[1] == "n" else m[1], match[2])
        at = match.end()
    return found


def parse(text: str) -> list[Sample]:
    """Samples of every readable line in exposition text."""
    found = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SAMPLE.fullmatch(line)
        if match is None:
            continue
        labels = _labels(match[2]) if match[2] else {}
        try:
            value = float(match[3])
        except ValueError:
            continue
        if labels is not None:
            found.append(Sample(match[1], labels, value))
    return found


def values(
    samples: Iterable[Sample], name: str, labels: Mapping[str, str] | None = None
) -> list[float]:
    """Values of the samples with a metric name and every wanted label."""
    wanted = (labels or {}).items()
    return [
        sample.value
        for sample in samples
        if sample.name == name and all(sample.labels.get(k) == v for k, v in wanted)
    ]
