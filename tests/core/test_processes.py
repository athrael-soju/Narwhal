"""Test process identity read from a /proc tree."""

from __future__ import annotations

import pytest

from narwhal.processes import Stat, stat, table


def stat_line(pid: int, name: str, state: str = "S", start: int = 4242) -> str:
    """Build a /proc stat line for `pid` with parent 1, group 7 and session 9."""
    rest = ["0"] * 15
    return f"{pid} ({name}) {state} 1 7 9 {' '.join(rest)} {start} 0 0\n"


@pytest.fixture
def proc(tmp_path):
    """Build a /proc tree with processes 10 and 11, malformed 12 and `self`."""
    entries = {
        "10": stat_line(10, "python3"),
        "11": stat_line(11, "a (weird) name", state="Z", start=99),
        "12": "12 (short) S 1\n",
    }
    for pid, text in entries.items():
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "stat").write_text(text)
    (tmp_path / "self").mkdir()
    return tmp_path


def test_stat_reads_the_identity_fields_after_a_name_holding_spaces_and_parentheses(proc):
    assert stat(11, proc) == Stat(state="Z", parent=1, group=7, session=9, start_ticks=99)


@pytest.mark.parametrize(("state", "running"), [("S", True), ("Z", False), ("X", False)])
def test_a_zombie_or_dead_process_is_not_running(state, running):
    assert Stat(state, 1, 1, 1, 1).running is running


def test_stat_rejects_a_line_with_too_few_fields(proc):
    with pytest.raises(ValueError, match="12/stat"):
        stat(12, proc)


def test_stat_raises_file_not_found_for_a_process_that_is_gone(proc):
    with pytest.raises(FileNotFoundError):
        stat(13, proc)


def test_table_holds_every_readable_process_and_skips_the_rest(proc):
    assert table(proc) == {10: stat(10, proc), 11: stat(11, proc)}
