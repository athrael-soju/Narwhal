"""The marker `narwhal deploy init` writes for each value it cannot derive.

`plan`, `run` and the fleet controller refuse an input that still holds it, naming the input,
so a value nobody set never reaches a stage.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Any

PLACEHOLDER = "CHANGE-ME"


def held(value: Any) -> bool:
    """Whether `value` is a string that still holds the marker."""
    return isinstance(value, str) and PLACEHOLDER in value


def problems(env: Mapping[str, str]) -> list[str]:
    """One problem for each `NARWHAL_` variable of `env` that still holds the marker."""
    return [
        f"{name} still holds {PLACEHOLDER}, the placeholder narwhal deploy init wrote; set it"
        for name, value in sorted(env.items())
        if name.startswith("NARWHAL_") and held(value)
    ]


def refuse(env: Mapping[str, str], found: list[str]) -> list[str]:
    """`found` with each problem that names a variable still holding the marker replaced by one
    that says so, first, since the variable's value is the marker and not a malformed value."""
    marked = [name for name, value in env.items() if name.startswith("NARWHAL_") and held(value)]
    pattern = re.compile(r"\b(" + "|".join(map(re.escape, marked)) + r")\b") if marked else None
    rest = [problem for problem in found if pattern is None or not pattern.search(problem)]
    return [*problems(env), *rest]


def paths(document: Any, path: str = "") -> Iterator[str]:
    """The dotted path of each string in `document` that still holds the marker, such as
    `spec.slo.ttftS` or `spec.engines.nodes[0].fabricInterface`."""
    if isinstance(document, Mapping):
        for key, value in document.items():
            yield from paths(value, f"{path}.{key}" if path else str(key))
    elif isinstance(document, list):
        for index, value in enumerate(document):
            # A launch entry is named by its variable, as fleet failures name it. Another
            # entry with a name, such as a host's, is named by its index.
            if (
                isinstance(value, Mapping)
                and set(value) <= {"name", "value"}
                and isinstance(value.get("name"), str)
            ):
                if held(value.get("value")):
                    yield f"{path} entry {value['name']}"
                continue
            yield from paths(value, f"{path}[{index}]")
    elif held(document):
        yield path
