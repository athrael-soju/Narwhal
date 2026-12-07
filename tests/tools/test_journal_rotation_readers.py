"""Tests for benchmark readers of a journal that rotation splits into two files."""

import json

import pytest

from narwhal.observability.journal import RunJournal
from tools.measurement.benchmark_evidence import cursor, read_journal
from tools.measurement.router_benchmark.run import journal_source


@pytest.mark.parametrize("before", [0, 3], ids=["empty-window-start", "rows-before-window"])
def test_read_journal_follows_a_rotation(tmp_path, before):
    path = tmp_path / "journal.jsonl"
    journal = RunJournal(path, max_bytes=8000)
    journal.open()
    for index in range(before):
        journal.write({"event": "before", "index": index})
    journal.flush()
    start = cursor(path)
    count = 0
    while not (tmp_path / "journal.jsonl.1").exists():
        journal.write({"event": "window", "index": count})
        journal.flush()
        count += 1
    journal.close()
    rows, diagnostics = read_journal(path, start, cursor(path))
    assert diagnostics == []
    assert [row["index"] for row in rows if row.get("event") == "window"] == list(range(count))


def test_read_journal_reports_a_replaced_journal(tmp_path):
    path = tmp_path / "journal.jsonl"
    path.write_text('{"a": 1}\n')
    start = cursor(path)
    path.rename(tmp_path / "moved.jsonl")
    path.write_text('{"a": 2}\n')
    rows, diagnostics = read_journal(path, start, cursor(path))
    assert rows == []
    assert [item["kind"] for item in diagnostics] == ["journal_replaced"]


def test_journal_source_reads_the_oldest_file(tmp_path):
    path = tmp_path / "journal.jsonl"
    (tmp_path / "journal.jsonl.1").write_text(json.dumps({"meta": {"source": "old"}}) + "\n")
    path.write_text('{"event": "row"}\n')
    assert journal_source(path) == "old"
