"""Tests for the metadata and the rows of the run journal."""

from __future__ import annotations

import json
import logging
import threading

import pytest

from narwhal.observability.journal import RunJournal, journal_files


@pytest.fixture(scope="module", autouse=True)
def build_stamp(tmp_path_factory):
    """Build stamp computed once before the journal tests."""
    journal = RunJournal(tmp_path_factory.mktemp("stamp") / "journal.jsonl")
    journal.open()
    journal.close()


def rows(path):
    """Rows of a journal file."""
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_open_creates_the_journal_and_writes_one_metadata_row(tmp_path):
    path = tmp_path / "runs" / "journal.jsonl"
    journal = RunJournal(path, extra={"admission": {"mode": "open"}})

    journal.open()
    journal.close()

    [meta] = rows(path)
    assert meta["meta"]["schema"] == "narwhal.journal"
    assert meta["meta"]["admission"] == {"mode": "open"}


def test_each_row_carries_the_schema_and_the_process_run(tmp_path):
    path = tmp_path / "journal.jsonl"
    journal = RunJournal(path, run="run-a")
    journal.open()

    journal.write({"rid": "r1", "terminal": "completed"})
    journal.close()

    assert rows(path)[1] == {
        "schema": "narwhal.journal",
        "schema_version": 1,
        "run": "run-a",
        "rid": "r1",
        "terminal": "completed",
    }


def test_each_process_gets_its_own_run_id_from_its_start_time(tmp_path):
    first = RunJournal(tmp_path / "j.jsonl", started=1700000000.9)
    second = RunJournal(tmp_path / "j.jsonl", started=1700000000.9)

    assert first.run.startswith("1700000000-")
    assert first.run != second.run


def test_a_reopened_journal_appends_a_metadata_row_per_writer(tmp_path):
    path = tmp_path / "journal.jsonl"
    for run in ("run-a", "run-b"):
        journal = RunJournal(path, run=run)
        journal.open()
        journal.write({"rid": run})
        journal.close()

    assert [("meta" in row, row.get("run")) for row in rows(path)] == [
        (True, None),
        (False, "run-a"),
        (True, None),
        (False, "run-b"),
    ]


def test_a_row_cannot_replace_the_schema_fields(tmp_path):
    journal = RunJournal(tmp_path / "journal.jsonl")
    journal.open()

    with pytest.raises(ValueError, match="schema_version"):
        journal.write({"schema_version": 9})
    journal.close()


class SlowFile:
    """File whose writes wait until the test releases them, as a busy disk does."""

    closed = False

    def __init__(self) -> None:
        self.release = threading.Event()
        self.lines: list[str] = []

    def write(self, line: str) -> None:
        """Wait for the release, then keep the line."""
        self.release.wait()
        self.lines.append(line)

    def close(self) -> None:
        """Close nothing."""


def test_a_row_is_queued_while_the_file_cannot_take_it(tmp_path):
    journal = RunJournal(tmp_path / "journal.jsonl", run="run-a")
    journal.open()
    journal._fh.close()
    journal._fh = slow = SlowFile()

    journal.write({"rid": "r1"})
    journal.write({"rid": "r2"})
    assert slow.lines == []

    slow.release.set()
    journal.flush()

    assert [json.loads(line)["rid"] for line in slow.lines] == ["r1", "r2"]
    journal.close()


def test_a_failed_write_logs_once_and_the_journal_keeps_writing(tmp_path, caplog):
    class FullFile(SlowFile):
        def write(self, line: str) -> None:
            raise OSError(28, "No space left on device")

    journal = RunJournal(tmp_path / "journal.jsonl")
    journal.open()
    journal._fh.close()
    journal._fh = FullFile()

    with caplog.at_level(logging.WARNING):
        for rid in ("r1", "r2"):
            journal.write({"rid": rid})
        journal.flush()

    assert [r.getMessage() for r in caplog.records] == [
        f"journal write to {tmp_path / 'journal.jsonl'} failed: [Errno 28] No space left on device"
    ]
    journal.close()


def test_opening_an_open_journal_keeps_one_writer(tmp_path):
    journal = RunJournal(tmp_path / "journal.jsonl", run="run-a")
    journal.open()
    journal.write({"rid": "r1"})
    first = journal._writer
    journal.open()
    journal.write({"rid": "r2"})
    second = journal._writer

    journal.close()

    assert [row.get("rid") for row in rows(tmp_path / "journal.jsonl")] == [None, "r1", None, "r2"]
    assert first is not None
    assert second is not None
    assert not first.is_alive()
    assert not second.is_alive()


@pytest.mark.parametrize("limit", [4096, 65536], ids=["4-kib", "64-kib"])
def test_a_journal_written_past_twice_its_limit_keeps_its_files_within_the_limit(tmp_path, limit):
    path = tmp_path / "journal.jsonl"
    journal = RunJournal(path, run="run-a", max_bytes=limit)
    journal.open()
    written = 0
    index = 0
    while written < 2 * limit:
        journal.write({"request": index, "pad": "x" * 100})
        written += 150
        index += 1
        journal.flush()
        assert sum(file.stat().st_size for file in journal_files(path)) <= limit
    journal.write({"request": "last"})
    journal.close()

    files = journal_files(path)
    assert files == [path.with_name("journal.jsonl.1"), path]
    assert rows(path)[0]["meta"]["schema"] == "narwhal.journal"
    assert rows(path)[-1]["request"] == "last"


def test_a_larger_journal_keeps_its_newest_rows_at_startup(tmp_path):
    path = tmp_path / "journal.jsonl"
    old = "".join(json.dumps({"request": index}) + "\n" for index in range(1000))
    for file in (path, path.with_name("journal.jsonl.1")):
        file.write_text(old)
    journal = RunJournal(path, run="run-a", max_bytes=4096)

    journal.open()
    journal.close()

    assert sum(file.stat().st_size for file in journal_files(path)) <= 4096
    kept = [row["request"] for row in rows(path.with_name("journal.jsonl.1"))]
    assert kept == list(range(kept[0], 1000))
    assert len(kept) > 100


def test_a_journal_without_a_limit_never_rotates(tmp_path):
    path = tmp_path / "journal.jsonl"
    journal = RunJournal(path, run="run-a")
    journal.open()
    for index in range(200):
        journal.write({"request": index, "pad": "x" * 100})
    journal.close()

    assert journal_files(path) == [path]
    assert len(rows(path)) == 201


def test_a_failed_reopen_after_rotation_is_retried_on_the_next_row(tmp_path, monkeypatch, caplog):
    path = tmp_path / "journal.jsonl"
    journal = RunJournal(path, run="run-a", max_bytes=4096)
    journal.open()
    real_open = type(path).open
    errors = [OSError(24, "Too many open files")]

    def open_failing_once(self, *args, **kwargs):
        if self == path and errors:
            raise errors.pop()
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "open", open_failing_once)
    with caplog.at_level(logging.WARNING):
        for index in range(60):
            journal.write({"request": index, "pad": "x" * 100})
        journal.close()

    files = journal_files(path)
    assert files == [path.with_name("journal.jsonl.1"), path]
    assert sum(file.stat().st_size for file in files) <= 4096
    assert rows(path)[-1]["request"] == 59
    assert [r.getMessage() for r in caplog.records] == [
        f"journal write to {path} failed: [Errno 24] Too many open files"
    ]


@pytest.mark.parametrize("pad", [0, 4000], ids=["small-row-next", "large-row-next"])
def test_a_failed_rename_loses_one_row_and_keeps_the_writer(tmp_path, monkeypatch, pad):
    path = tmp_path / "journal.jsonl"
    journal = RunJournal(path, run="run-a", max_bytes=16384)
    journal.open()
    journal.write({"request": "first", "pad": "x" * 5000})
    journal.flush()
    real_replace = type(path).replace
    errors = [OSError(5, "Input/output error")]

    def replace_failing_once(self, target):
        if errors:
            raise errors.pop()
        return real_replace(self, target)

    monkeypatch.setattr(type(path), "replace", replace_failing_once)
    journal.write({"request": "lost", "pad": "x" * 4000})
    journal.write({"request": "next", "pad": "x" * pad})
    journal.close()

    found = [row["request"] for file in journal_files(path) for row in rows(file) if "run" in row]
    assert found == ["first", "next"]


def test_a_journal_deleted_while_open_starts_again_at_the_next_rotation(tmp_path):
    path = tmp_path / "journal.jsonl"
    journal = RunJournal(path, run="run-a", max_bytes=8192)
    journal.open()
    path.unlink()
    for index in range(60):
        journal.write({"request": index, "pad": "x" * 100})
    journal.close()

    assert rows(path)[-1]["request"] == 59


def test_restarts_keep_a_journal_within_its_limit(tmp_path):
    path = tmp_path / "journal.jsonl"
    for index in range(60):
        journal = RunJournal(path, run=f"run-{index}", max_bytes=8192)
        journal.open()
        journal.write({"request": index, "pad": "x" * 100})
        journal.close()
        assert sum(file.stat().st_size for file in journal_files(path)) <= 8192
