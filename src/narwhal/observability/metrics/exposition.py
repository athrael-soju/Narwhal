"""Prometheus text exposition: the lines Narwhal writes, the samples it reads, and histograms."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

# Histogram bucket edges as fractions of the SLO.
_SLO_FRACTIONS = (0.025, 0.05, 0.1, 0.2, 0.35, 0.5, 0.7, 1.0, 1.5, 3.0, 10.0)


def buckets_for(slo_s: float) -> tuple[float, ...]:
    """Scale histogram edges to an SLO in seconds."""
    return tuple(round(f * slo_s, 6) for f in _SLO_FRACTIONS)


def slo_label(slo_s: float) -> str:
    """Label value naming the target that scaled a histogram's edges."""
    return f"{slo_s:g}"


@dataclass
class Histogram:
    """Prometheus histogram with fixed bucket edges."""

    buckets: tuple[float, ...]
    counts: list[int] = field(default_factory=list)
    total: float = 0.0
    n: int = 0
    labels: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.counts:
            self.counts = [0] * len(self.buckets)

    def observe(self, value: float) -> None:
        """Add `value` to the bucket counts, sum and count."""
        self.total += value
        self.n += 1
        for i, edge in enumerate(self.buckets):
            if value <= edge:
                self.counts[i] += 1

    def render(self, name: str, help_text: str) -> list[str]:
        """Render the histogram's Prometheus exposition lines."""
        return [f"# HELP {name} {help_text}", f"# TYPE {name} histogram", *self.samples(name)]

    def samples(self, name: str) -> list[str]:
        """Render this series' bucket, sum and count lines without the family header."""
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
    """Render several labelled series of one histogram family."""
    out = [f"# HELP {name} {help_text}", f"# TYPE {name} histogram"]
    for histogram in series:
        out += histogram.samples(name)
    return out


def slo_histogram(slo_s: float) -> Histogram:
    """Histogram whose edges scale with `slo_s`, labelled with that target."""
    return Histogram(buckets_for(slo_s), labels={"slo": slo_label(slo_s)})


def metric_lines(
    name: str,
    help_text: str,
    kind: str,
    samples: Sequence[tuple[Mapping[str, str], float | int | str]],
) -> list[str]:
    """Return one metric family's HELP, TYPE and sample lines; a str value is written as given."""
    out = [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"]
    out += [f"{name}{label_text(labels)} {value}" for labels, value in samples]
    return out


def escape(value: str) -> str:
    """Escape a label value's backslashes, double quotes and newlines."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def label_text(labels: Mapping[str, str]) -> str:
    """Return the `{name="value",...}` part of a sample line, or "" without labels."""
    if not labels:
        return ""
    return "{" + ",".join(f'{k}="{escape(v)}"' for k, v in labels.items()) + "}"


@dataclass(frozen=True)
class Sample:
    """One sample line: the series name, its labels with values unescaped, and its value."""

    name: str
    labels: Mapping[str, str]
    value: float


# A sample line may end with a timestamp, and in OpenMetrics with a `# {...} value` exemplar.
_SAMPLE = re.compile(
    r"([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*?)\})?\s+(\S+)(?:\s+-?[0-9]+)?(?:\s*#\s*\{.*)?"
)
_LABEL = re.compile(r'\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"((?:[^"\\]|\\.)*)"\s*(?:,|$)')
_UNESCAPE = re.compile(r"\\(.)")


def _labels(text: str) -> dict[str, str] | None:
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
    """Return the samples of a Prometheus text document, skipping comments and unreadable lines."""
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
    """Return the values of `name`'s samples whose labels include every one of `labels`."""
    wanted = (labels or {}).items()
    return [
        sample.value
        for sample in samples
        if sample.name == name and all(sample.labels.get(k) == v for k, v in wanted)
    ]
