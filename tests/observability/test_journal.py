"""Tests for the metadata and the rows of the run journal."""

from __future__ import annotations

import json

import pytest

from narwhal.observability.journal import RunJournal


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
