"""Tests for marking the plain text of Markdown outside code and link targets."""

from __future__ import annotations

import pytest

from tools.maintenance.markdown_spans import outside_code


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a `b` c", "A `b` C"),
        ("a ``b `c` d`` e", "A ``b `c` d`` E"),
        ("see [x](a.md) y", "SEE [X](a.md) Y"),
        ("a ` b", "A ` B"),
    ],
    ids=["code", "double", "link", "unpaired"],
)
def test_marks_only_plain_text(text, expected):
    assert outside_code(text, str.upper) == expected
