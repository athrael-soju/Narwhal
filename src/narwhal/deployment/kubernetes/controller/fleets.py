"""Readers for the fields of a NarwhalFleet document."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...spec.fleet_resource.identity import REQUESTED_AT


def generation(fleet: Mapping[str, Any]) -> int:
    """Generation of a fleet, at least 1."""
    value = (fleet.get("metadata") or {}).get("generation")
    return value if isinstance(value, int) and value > 0 else 1


def requested_at(fleet: Mapping[str, Any]) -> str:
    """Value of the requested-at annotation of a fleet, or an empty string."""
    return str(((fleet.get("metadata") or {}).get("annotations") or {}).get(REQUESTED_AT) or "")


def uid(fleet: Mapping[str, Any]) -> str:
    """UID of a fleet, or an empty string."""
    return str((fleet.get("metadata") or {}).get("uid") or "")


def spec(fleet: Mapping[str, Any]) -> Mapping[str, Any]:
    """Spec of a fleet, empty when the fleet has none."""
    spec = fleet.get("spec")
    return spec if isinstance(spec, Mapping) else {}
