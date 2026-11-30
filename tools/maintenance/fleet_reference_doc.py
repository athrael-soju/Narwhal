"""Write the NarwhalFleet field tables and the `.env` mapping table in the docs.

The field tables of docs/deploy/NarwhalFleet.md come from the `NarwhalFleet` schema. The
mapping table of docs/operate/04-Upgrade-and-Validate.md comes from `fleet_spec.MAPPING`.
Run it after changing `SCHEMA` in `src/narwhal/deployment/fleet_resource.py` or the mapping in
`src/narwhal/deployment/fleet_spec.py`. With `--check` it changes nothing and exits 1 when a
page differs. The unit suite runs that check.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from narwhal.deployment import fleet_resource, fleet_spec

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "docs/deploy/NarwhalFleet.md"
SOURCE = "SCHEMA in src/narwhal/deployment/fleet_resource.py"
BEGIN = (
    f"<!-- Generated from {SOURCE} by tools/maintenance/fleet_reference_doc.py. "
    "Edit the schema, then run the tool. -->"
)
END = "<!-- End of the generated field tables. -->"
MAPPING_PAGE = ROOT / "docs/operate/04-Upgrade-and-Validate.md"
MAPPING_SOURCE = "MAPPING in src/narwhal/deployment/fleet_spec.py"
MAPPING_BEGIN = (
    f"<!-- Generated from {MAPPING_SOURCE} by tools/maintenance/fleet_reference_doc.py. "
    "Edit the mapping, then run the tool. -->"
)
MAPPING_END = "<!-- End of the generated mapping table. -->"
# The router fleet-file sections that fleet-control overlays set. They are files, not variables.
OVERLAYS = (
    "Fleet-control overlays of the router fleet file's `controller`, `serving` and "
    "`recovery` sections",
    "`spec.controller`, `spec.serving` and `spec.recovery`, with the same keys in camelCase",
)
# An object whose properties are the stage names is written once, as `<stage>`.
STAGE_KEY = "<stage>"


def _code(value: Any) -> str:
    if isinstance(value, bool):
        return f"`{'true' if value else 'false'}`"
    return f"`{value}`"


def _type(node: Mapping[str, Any]) -> str:
    kind = node.get("type", "object")
    if kind == "array":
        return f"list of {_type(node['items'])}s"
    if kind == "object" and "additionalProperties" in node:
        return f"map of {_type(node['additionalProperties'])}s"
    return str(kind)


def _limits(node: Mapping[str, Any]) -> list[str]:
    """Return the bounds, choices, default and CEL rules of one field, in words."""
    found = []
    if "enum" in node:
        found.append("One of " + ", ".join(_code(item) for item in node["enum"]) + ".")
    if "minimum" in node and "maximum" in node:
        found.append(f"From {node['minimum']} to {node['maximum']}.")
    elif "minimum" in node:
        found.append(f"At least {node['minimum']}.")
    if "maxLength" in node and "enum" not in node:
        least = node.get("minLength", 0)
        if least:
            found.append(f"{least} to {node['maxLength']} characters.")
        else:
            found.append(f"At most {node['maxLength']} characters.")
    if "minItems" in node:
        found.append(f"{node['minItems']} to {node['maxItems']} items.")
    elif "maxItems" in node:
        found.append(f"At most {node['maxItems']} items.")
    if node.get("x-kubernetes-list-type") == "map":
        keys = ", ".join(_code(key) for key in node["x-kubernetes-list-map-keys"])
        found.append(f"Each item's {keys} is unique.")
    if "maxProperties" in node:
        found.append(f"At most {node['maxProperties']} entries.")
    if "default" in node:
        found.append(f"Default {_code(node['default'])}.")
    found.extend(
        f"API server rule: {rule['message']}." for rule in node.get("x-kubernetes-validations", [])
    )
    return found


def _properties(node: Mapping[str, Any]) -> Mapping[str, Any]:
    properties = node.get("properties") or {}
    if set(properties) == set(fleet_resource.TIMEOUT_STAGES):
        # Every stage has the same field. One row stands for them all.
        return {STAGE_KEY: properties[fleet_resource.TIMEOUT_STAGES[0]]}
    return properties


def target(field: str) -> str:
    """Return the target that reads `field`: SSH, Kubernetes, or both."""
    for path, name in fleet_resource.TARGET_ONLY.items():
        if field == path or field.startswith((path + ".", path + "[")):
            return name
    return "Both"


def required(field: str, structural: bool) -> str:
    """When `field` is required: always (Yes), or on one target only."""
    if structural:
        return "Yes"
    if field in fleet_resource.KUBERNETES_REQUIRED_FIELDS:
        return "Kubernetes"
    if field == "spec.ssh" or field in fleet_resource.SSH_REQUIRED_FIELDS:
        return "SSH"
    return ""


def rows(node: Mapping[str, Any], path: str) -> Iterator[tuple[str, Mapping[str, Any], bool]]:
    """Each field below `node`, depth first, as (path, schema, required)."""
    required = set(node.get("required") or [])
    for name, child in _properties(node).items():
        field = f"{path}.{name}"
        yield field, child, name in required
        if child.get("type") == "array" and child["items"].get("type") == "object":
            yield from rows(child["items"], field + "[]")
        elif child.get("type") == "object":
            yield from rows(child, field)


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def table(node: Mapping[str, Any], path: str, *, required_column: bool = True) -> str:
    head = (
        "| Field | Type | Target | Required | Description |"
        if required_column
        else "| Field | Type | Description |"
    )
    lines = [head, "| --- | --- | --- | --- | --- |" if required_column else "| --- | --- | --- |"]
    for field, child, needed in rows(node, path):
        description = child.get("description", "").rstrip(".")
        if field.endswith("." + STAGE_KEY):
            description = description.replace(f" {fleet_resource.TIMEOUT_STAGES[0]} ", " ")
            description = f"{description}, for each stage by name" if description else ""
        text = " ".join([f"{description}." if description else "", *_limits(child)]).strip()
        cells = [f"`{field}`", _type(child)]
        if required_column:
            cells.extend([target(field), required(field, needed)])
        cells.append(_cell(text))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _rules(node: Mapping[str, Any]) -> str:
    return "\n".join(f"- {rule['message']}." for rule in node.get("x-kubernetes-validations", []))


def tables() -> str:
    """Return the generated part of the page: the resource's rules, then its fields.

    The fields are the spec's and then the status's.
    """
    schema = fleet_resource.SCHEMA
    spec = schema["properties"]["spec"]
    status = schema["properties"]["status"]
    columns = "\n".join(
        f"| {column['name']} | `{column['jsonPath']}` |"
        for column in fleet_resource.PRINTER_COLUMNS
    )
    return "\n\n".join(
        [
            f"`apiVersion: {fleet_resource.API_VERSION}`, `kind: {fleet_resource.KIND}`, "
            f"scope `Namespaced`, plural `{fleet_resource.PLURAL}`, category `narwhal`. "
            "The API server refuses a fleet that breaks these rules:",
            _rules(schema) + "\n" + _rules(spec),
            "### Spec",
            "Target names which target reads a field: SSH hosts, Kubernetes, or both. A field "
            "marked Yes is required whenever the field that holds it is set; one marked SSH or "
            "Kubernetes is required on that target only. Every other field is optional, and the "
            "description states its default where it has one.",
            table(spec, "spec"),
            "### Status",
            "The controller writes the status; nothing else may.",
            table(status, "status", required_column=False),
            "`kubectl get narwhalfleet` prints these columns:",
            "| Column | From |\n| --- | --- |\n" + columns,
        ]
    )


# A field the mapping names: of the fleet, or of the secrets file.
_FIELD = re.compile(
    r"(?<![\w.-])((?:spec|metadata)\.[A-Za-z0-9.\[\]<>=-]*[A-Za-z0-9\]>]"
    r"|(?:routerToken|engineKey|modelToken|sshPasswords)(?:\.<host>)?"
    r"|--config|images\.narwhal)"
)


def mapping() -> str:
    """Return the table of each `.env` variable and the field that replaces it."""
    lines = ["| `.env` variable | Replaced by |", "| --- | --- |"]
    for row in fleet_spec.MAPPING:
        field = _FIELD.sub(r"`\1`", row.field.removeprefix("none: "))
        if row.field.startswith("none: "):
            field = f"Nothing: {field}"
        variables = re.sub(
            r"\b(NARWHAL_[A-Za-z0-9_<>]+)|(?<=, )(_[A-Z0-9_]+)", r"`\1\2`", row.shown
        )
        lines.append(f"| {_cell(variables)} | {_cell(field[:1].upper() + field[1:])} |")
    lines.append(f"| {OVERLAYS[0]} | {OVERLAYS[1]} |")
    return "\n".join(lines)


def _replace(text: str, page: Path, begin: str, end: str, body: str) -> str:
    if text.count(begin) != 1:
        raise ValueError(f"{page} needs one block that begins {begin}")
    head, rest = text.split(begin)
    if end not in rest:
        raise ValueError(f"{page}: the generated block has no end marker")
    _, tail = rest.split(end, 1)
    return f"{head}{begin}\n\n{body}\n\n{end}{tail}"


def render(text: str) -> str:
    """`text` with its generated block replaced by the schema's tables."""
    return _replace(text, PAGE, BEGIN, END, tables())


def render_mapping(text: str) -> str:
    """`text` with its generated block replaced by the mapping table."""
    return _replace(text, MAPPING_PAGE, MAPPING_BEGIN, MAPPING_END, mapping())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check", action="store_true", help="exit 1 when a page differs, and change nothing"
    )
    args = parser.parse_args(argv)
    stale = 0
    for page, source, write in (
        (PAGE, SOURCE, render),
        (MAPPING_PAGE, MAPPING_SOURCE, render_mapping),
    ):
        text = page.read_text()
        rendered = write(text)
        if rendered == text:
            continue
        if args.check:
            print(f"{page.relative_to(ROOT)} differs from {source}; run {__file__}")
            stale = 1
        else:
            page.write_text(rendered)
            print(f"wrote {page.relative_to(ROOT)}")
    return stale


if __name__ == "__main__":
    sys.exit(main())
