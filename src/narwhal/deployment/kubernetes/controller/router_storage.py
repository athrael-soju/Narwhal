"""Check for a change of the router storage, which a StatefulSet cannot take."""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from .. import objects as kubernetes_objects

_SUFFIXES = {
    "": 1,
    "k": 10**3,
    "K": 10**3,
    "M": 10**6,
    "G": 10**9,
    "T": 10**12,
    "P": 10**15,
    "E": 10**18,
    "Ki": 2**10,
    "Mi": 2**20,
    "Gi": 2**30,
    "Ti": 2**40,
    "Pi": 2**50,
    "Ei": 2**60,
}


_QUANTITY = re.compile(r"([0-9]+(?:\.[0-9]+)?)([kKMGTPE]i?)?")


def quantity(text: str) -> Decimal | None:
    """Value of a Kubernetes quantity, or None when the text is not a quantity."""
    match = _QUANTITY.fullmatch(text.strip()) if isinstance(text, str) else None
    if match is None:
        return None
    try:
        return Decimal(match[1]) * _SUFFIXES[match[2] or ""]
    except InvalidOperation:
        return None


def router_storage_change(live: Mapping[str, Any], routers: Mapping[str, Any]) -> str | None:
    """Message when the routers block changes the storage of the router StatefulSet, or None."""
    templates = (live.get("spec") or {}).get("volumeClaimTemplates") or []
    template = next(
        (
            t
            for t in templates
            if (t.get("metadata") or {}).get("name") == kubernetes_objects.ROUTER_VOLUME
        ),
        None,
    )
    wanted_class = routers.get("storageClassName")
    claims = ", ".join(
        f"{kubernetes_objects.ROUTER_VOLUME}-{pod}" for pod in kubernetes_objects.ROUTER_PODS
    )
    immutable = (
        ". A StatefulSet's volume claim templates cannot change. Put the routers block back, "
        f"or delete the StatefulSet {kubernetes_objects.ROUTER_SET}"
    )
    if template is None:
        if not wanted_class:
            return None
        return (
            f"spec.routers.storageClassName is {wanted_class}, and the router volumes are "
            f"emptyDir volumes{immutable}, and the next pass makes it again with the claims"
        )
    spec = template.get("spec") or {}
    changed = []
    held_class = spec.get("storageClassName")
    if not wanted_class:
        changed.append(
            "spec.routers.storageClassName is unset, so the routers would use emptyDir "
            f"volumes, and the router volumes are claims of {held_class}"
        )
    elif held_class != wanted_class:
        changed.append(
            f"spec.routers.storageClassName is {wanted_class}, and the router volumes use "
            f"{held_class}"
        )
    held = str(((spec.get("resources") or {}).get("requests") or {}).get("storage", ""))
    wanted = str(routers.get("size", ""))
    if wanted_class and (quantity(held) is None or quantity(held) != quantity(wanted)):
        changed.append(f"spec.routers.size is {wanted}, and the router volumes hold {held}")
    if not changed:
        return None
    return (
        "; ".join(changed)
        + f"{immutable} and the claims {claims}, which loses the routers' journals and "
        "handoff state, and the next pass makes them again"
    )
