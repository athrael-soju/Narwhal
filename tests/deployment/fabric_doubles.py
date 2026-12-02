"""Stand-ins for the fabric plan's groups, edges and samples, and for launch documents."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from narwhal.deployment.spec.hosts import Host


@dataclass(frozen=True)
class Group:
    """A fabric group, named by its first role."""

    roles: tuple[str, ...]

    @property
    def name(self) -> str:
        return self.roles[0]


@dataclass(frozen=True)
class Edge:
    """A directed edge between two hosts of the fabric plan."""

    source: Host
    destination: Host

    @property
    def name(self) -> str:
        return f"{self.source.id}-to-{self.destination.id}"


@dataclass(frozen=True)
class Sample:
    """A named fabric sample."""

    name: str


@dataclass(frozen=True)
class Observation:
    """A sample and the route fingerprint observed for it."""

    sample: Sample
    fingerprint: str


@dataclass(frozen=True)
class Document:
    """The launch and contract of an attestation document."""

    launch: dict
    contract: Any


class Contract:
    """An engine contract with fixed fields."""

    def fields(self) -> dict:
        return {"engine": "contract"}


def document(path: Path) -> Document:
    """Read a launch file into the parts of a launch document the stages read."""
    return Document(json.loads(Path(path).read_text())["launch"], Contract())
