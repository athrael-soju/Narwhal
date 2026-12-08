"""Tests for the process state read from /proc."""

from __future__ import annotations

import signal
import time
from types import SimpleNamespace

import pytest

from narwhal import processes
from narwhal.processes import Stat, stat, table


def stat_line(pid: int, name: str, state: str = "S", start: int = 4242) -> str:
    """Line of a /proc stat file."""
    rest = ["0"] * 15
    return f"{pid} ({name}) {state} 1 7 9 {' '.join(rest)} {start} 0 0\n"


@pytest.fixture
def proc(tmp_path):
    """Fake /proc with a running process, a zombie and a truncated stat file."""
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


DARWIN_PS = (
    "    1 Ss       0     1 Thu Dec  3 07:00:31 2026\n"
    "  412 R+       1   412 Thu Dec  3 07:01:21 2026\n"
    "  413 Z      412   412 Thu Dec  3 07:01:21 2026\n"
    "garbage line\n"
)


def test_darwin_stats_count_start_ticks_from_the_epoch_and_keep_the_state_letter():
    first = int(time.mktime(time.strptime("Thu Dec  3 07:00:31 2026", "%a %b %d %H:%M:%S %Y")))

    found = processes.darwin_stats(DARWIN_PS, {412: 400})

    ticks = processes.CLOCK_TICKS
    assert found[1] == processes.Stat("S", 0, 1, 1, first * ticks)
    assert found[412] == processes.Stat("R", 1, 412, 400, (first + 50) * ticks)
    assert not found[413].running
    assert set(found) == {1, 412, 413}


def test_a_darwin_start_time_stays_the_same_when_the_boot_time_changes(monkeypatch):
    boots = iter((1_764_745_000, 1_764_745_009))

    def run(argv, **_):
        ps = argv[0] == "/bin/ps"
        return SimpleNamespace(stdout=DARWIN_PS if ps else f"{{ sec = {next(boots)}, usec = 0 }}")

    monkeypatch.setattr(processes, "DARWIN", True)
    monkeypatch.setattr(processes.subprocess, "run", run)

    assert processes.stat(412) == processes.stat(412)


def test_signal_started_without_pidfd_kills_only_the_process_that_started_then(monkeypatch):
    monkeypatch.delattr(processes.os, "pidfd_open", raising=False)
    monkeypatch.setattr(processes, "stat", lambda pid: processes.Stat("S", 1, pid, pid, 7))
    sent = []
    monkeypatch.setattr(processes.os, "kill", lambda pid, sig: sent.append((pid, sig)))

    processes.signal_started(10, 7, signal.SIGTERM)
    processes.signal_started(11, 8, signal.SIGTERM)

    assert sent == [(10, signal.SIGTERM)]
