"""The fields of a NarwhalFleet object that the controller reads."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...spec.fleet_resource.identity import REQUESTED_AT


def generation(fleet: Mapping[str, Any]) -> int:
    """Return the fleet's metadata generation, or 1 when it has none."""
    value = (fleet.get("metadata") or {}).get("generation")
    return value if isinstance(value, int) and value > 0 else 1


def requested_at(fleet: Mapping[str, Any]) -> str:
    """Return the fleet's requested-at annotation, or an empty string."""
    return str(((fleet.get("metadata") or {}).get("annotations") or {}).get(REQUESTED_AT) or "")


def uid(fleet: Mapping[str, Any]) -> str:
    """Return the fleet's UID, or an empty string."""
    return str((fleet.get("metadata") or {}).get("uid") or "")


def spec(fleet: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the fleet's spec, or an empty mapping."""
    spec = fleet.get("spec")
    return spec if isinstance(spec, Mapping) else {}
