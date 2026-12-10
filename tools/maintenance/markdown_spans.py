"""Markdown text split into the parts that generated pages may mark as code."""

from __future__ import annotations

import re
from collections.abc import Callable

# An inline code span of any backtick count, or the target of a link.
KEPT = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)|\]\([^)\s]*\)")


def outside_code(text: str, mark: Callable[[str], str], kept: Callable[[str], str] = str) -> str:
    """Apply mark to the text outside inline code and link targets, and kept to the rest."""
    parts = []
    last = 0
    for match in KEPT.finditer(text):
        parts.append(mark(text[last : match.start()]))
        parts.append(kept(match[0]))
        last = match.end()
    parts.append(mark(text[last:]))
    return "".join(parts)
