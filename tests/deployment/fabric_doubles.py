"""Stand-ins for the fabric plan's groups, edges and samples, and for launch documents."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from narwhal.deployment.hosts import Host


@dataclass(frozen=True)
class Group:
    roles: tuple[str, ...]

    @property
    def name(self) -> str:
        return self.roles[0]


@dataclass(frozen=True)
class Edge:
    source: Host
    destination: Host

    @property
    def name(self) -> str:
        return f"{self.source.id}-to-{self.destination.id}"


@dataclass(frozen=True)
class Sample:
    name: str


@dataclass(frozen=True)
class Observation:
    sample: Sample
    fingerprint: str


@dataclass(frozen=True)
class Document:
    launch: dict
    contract: Any


class Contract:
    def fields(self) -> dict:
        return {"engine": "contract"}


def document(path: Path) -> Document:
    """Read a launch file into the parts of a launch document the stages read."""
    return Document(json.loads(Path(path).read_text())["launch"], Contract())
