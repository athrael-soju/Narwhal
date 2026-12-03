"""Builders for the fields and CEL rules of the NarwhalFleet schema."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .patterns import DECIMAL, DOT_SEGMENT, HOST_PATH_REFUSED, NORMALISED


def cel_rule(rule: str, message: str) -> dict:
    """CEL validation rule with its message."""
    return {"rule": rule, "message": message}


def cel_match(pattern: str) -> str:
    """CEL expression that matches the value against a pattern."""
    if "'" in pattern:
        raise ValueError("a CEL pattern must not hold a single quote")
    return f"self.matches(r'{pattern}')"


def string_field(
    description: str,
    max_length: int,
    *,
    pattern: str | None = None,
    enum: Sequence[str] = (),
    min_length: int | None = None,
    default: str | None = None,
    rules: Sequence[dict] = (),
    format: str | None = None,
) -> dict:
    """Schema of a string field."""
    node: dict[str, Any] = {"type": "string", "description": description, "maxLength": max_length}
    if min_length is not None:
        node["minLength"] = min_length
    if pattern is not None:
        node["pattern"] = pattern
    if enum:
        node["enum"] = list(enum)
    if format is not None:
        node["format"] = format
    if default is not None:
        node["default"] = default
    if rules:
        node["x-kubernetes-validations"] = list(rules)
    return node


def integer_field(
    description: str, minimum: int, maximum: int, *, default: int | None = None
) -> dict:
    """Schema of an integer field with its range."""
    node: dict[str, Any] = {
        "type": "integer",
        "description": description,
        "minimum": minimum,
        "maximum": maximum,
    }
    if default is not None:
        node["default"] = default
    return node


def boolean_field(
    description: str, *, default: bool | None = None, rules: Sequence[dict] = ()
) -> dict:
    """Schema of a boolean field."""
    node: dict[str, Any] = {"type": "boolean", "description": description}
    if default is not None:
        node["default"] = default
    if rules:
        node["x-kubernetes-validations"] = list(rules)
    return node


def object_field(
    description: str,
    properties: Mapping[str, dict],
    *,
    required: Sequence[str] = (),
    rules: Sequence[dict] = (),
    default: Mapping[str, Any] | None = None,
) -> dict:
    """Schema of an object field with its properties."""
    node: dict[str, Any] = {
        "type": "object",
        "description": description,
        "properties": dict(properties),
    }
    if required:
        node["required"] = list(required)
    if default is not None:
        node["default"] = dict(default)
    if rules:
        node["x-kubernetes-validations"] = list(rules)
    return node


def array_field(
    description: str,
    items: dict,
    max_items: int,
    *,
    min_items: int | None = None,
    map_keys: Sequence[str] = (),
    rules: Sequence[dict] = (),
) -> dict:
    """Schema of an array field, a map list when it has keys."""
    node: dict[str, Any] = {"type": "array", "description": description, "items": items}
    if min_items is not None:
        node["minItems"] = min_items
    node["maxItems"] = max_items
    if map_keys:
        node["x-kubernetes-list-type"] = "map"
        node["x-kubernetes-list-map-keys"] = list(map_keys)
    else:
        node["x-kubernetes-list-type"] = "atomic"
    if rules:
        node["x-kubernetes-validations"] = list(rules)
    return node


def decimal_field(
    description: str,
    *,
    positive: bool = True,
    at_least_one: bool = False,
    default: str | None = None,
) -> dict:
    """Schema of a decimal number written as a string."""
    rules = []
    if at_least_one:
        rules.append(cel_rule("double(self) >= 1.0", "must be at least 1"))
    elif positive:
        rules.append(cel_rule("double(self) > 0.0", "must be greater than 0"))
    return string_field(description, 16, pattern=DECIMAL, rules=rules, default=default)


def lengths_field(description: str, *, default: Sequence[int] | None = None) -> dict:
    """Schema of a list of token counts."""
    node = array_field(description, integer_field("A token count", 1, 10_000_000), 64, min_items=1)
    if default is not None:
        node["default"] = list(default)
    return node


UNRESERVED = cel_rule(
    "!" + cel_match(r"^([^/]*\.)?(kubernetes|k8s)\.io/"),
    "the kubernetes.io and k8s.io domains are reserved",
)


def read_only_field() -> dict:
    """Schema of the readOnly field of a model volume, which is always true."""
    return boolean_field(
        "Always true: engines read the model and never write it",
        default=True,
        rules=[cel_rule("self", "the model volume is mounted read-only")],
    )


def absolute_path_field(description: str, *, host: bool = False) -> dict:
    """Schema of a normalised absolute path, with host system directories refused on request."""
    rules = [cel_rule("!" + cel_match(DOT_SEGMENT), "must not hold a . or .. segment")]
    if host:
        rules.append(
            cel_rule(
                "!" + cel_match(HOST_PATH_REFUSED),
                "must not be or lie in a node's system, kubelet or container runtime directory",
            )
        )
    return string_field(description, 4096, pattern=NORMALISED, rules=rules)
