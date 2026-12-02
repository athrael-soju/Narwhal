"""The CustomResourceDefinition built from the schema, its digest and the spec defaults."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from ....contracts import API_GROUP as GROUP
from .identity import (
    CRD_LABELS,
    CRD_NAME,
    KIND,
    LIST_KIND,
    PLURAL,
    SCHEMA_SHA256,
    SINGULAR,
    VERSION,
)
from .schema import PRINTER_COLUMNS, SCHEMA


def crd_spec() -> dict:
    """Return the CRD's spec."""
    return {
        "group": GROUP,
        "names": {
            "kind": KIND,
            "listKind": LIST_KIND,
            "plural": PLURAL,
            "singular": SINGULAR,
            "categories": ["narwhal"],
        },
        "scope": "Namespaced",
        "versions": [
            {
                "name": VERSION,
                "served": True,
                "storage": True,
                "schema": {"openAPIV3Schema": SCHEMA},
                "subresources": {"status": {}},
                "additionalPrinterColumns": PRINTER_COLUMNS,
            }
        ],
    }


def canonical(document: Any) -> bytes:
    """Return `document` as compact JSON with sorted keys."""
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


def schema_digest() -> str:
    """Return the SHA-256 of the CRD's spec, which its `SCHEMA_SHA256` annotation carries."""
    return hashlib.sha256(canonical(crd_spec())).hexdigest()


def stored_digest(stored: Mapping[str, Any]) -> str:
    """Return the SHA-256 of a CRD the API server returned, over the fields `crd_spec()` sets."""
    spec = block(stored, "spec")
    return hashlib.sha256(canonical({key: spec.get(key) for key in crd_spec()})).hexdigest()


def crd_current(stored: Mapping[str, Any]) -> bool:
    """Return whether a stored CRD holds this module's schema."""
    return (
        block(stored, "metadata").get("name") == CRD_NAME
        and stored_digest(stored) == schema_digest()
    )


def crd() -> dict:
    """Return the CRD, as the narwhal chart's crds/ directory holds it."""
    return {
        "apiVersion": "apiextensions.k8s.io/v1",
        "kind": "CustomResourceDefinition",
        "metadata": {
            "name": CRD_NAME,
            "labels": dict(CRD_LABELS),
            "annotations": {SCHEMA_SHA256: schema_digest()},
        },
        "spec": crd_spec(),
    }


def with_defaults(value: Any, schema: Mapping[str, Any] = SCHEMA) -> Any:
    """Return `value` with the schema's defaults filled in, as the API server fills them in."""
    if isinstance(value, Mapping) and schema.get("type", "object") == "object":
        filled = dict(value)
        for name, child in (schema.get("properties") or {}).items():
            if name not in filled and "default" in child:
                filled[name] = json.loads(json.dumps(child["default"]))
            if name in filled:
                filled[name] = with_defaults(filled[name], child)
        return filled
    if isinstance(value, list) and schema.get("type") == "array":
        return [with_defaults(item, schema["items"]) for item in value]
    return value


def block(document: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """Return the mapping under `name`, or an empty one."""
    value = document.get(name)
    return value if isinstance(value, Mapping) else {}
