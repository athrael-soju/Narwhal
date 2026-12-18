"""Tests for the saved residency index of a sidecar and its binding to one engine process."""

from __future__ import annotations

import tracemalloc

import msgpack
import pytest

from narwhal.contracts import RESIDENCY_STATE, versioned
from narwhal.engines import residency_state
from narwhal.engines.attestation import EngineIdentity
from narwhal.engines.kv_events import StoredBlocks
from narwhal.engines.residency import ResidencyIndex
from narwhal.engines.residency_state import ResidencyState

ENGINE = EngineIdentity("0.34.0", 1500.25)


def known(*sequences: int) -> ResidencyIndex:
    """Index that stored one block in each batch."""
    found = ResidencyIndex("m", "t")
    for sequence in sequences:
        found.apply(sequence, [StoredBlocks((sequence,), None, (sequence, sequence), 2)])
    return found


def groups() -> ResidencyIndex:
    """Index of a full and a sliding-window group, with a repeated block and an unnamed block."""
    found = ResidencyIndex("m", "t")
    full = {"group": 0, "kind": "full_attention"}
    window = {"group": 1, "kind": "sliding_window", "sliding_window": 4}
    found.apply(
        0,
        [
            StoredBlocks((b"a", b"b", b"c"), None, (1, 2, 3, 4, 5, 6), 2, **full),
            StoredBlocks((b"d",), None, (1, 2), 2, **window),
            StoredBlocks((b"e",), b"unknown", (7, 8), 2, **full),
        ],
    )
    found.apply(1, [StoredBlocks((b"a",), None, (1, 2), 2, **full)])
    return found


def pages() -> ResidencyIndex:
    """Index of one-token pages with an adapter, two of them stored twice."""
    found = ResidencyIndex("m", "t", min_block_tokens=4)
    hashes, tokens = tuple(range(1, 10)), tuple(range(9))
    found.apply(0, [StoredBlocks(hashes, None, tokens, 1, "a", (("a",),) * 9)])
    found.apply(1, [StoredBlocks((1, 2), None, (0, 1), 1)])
    return found


def filled(count: int, **options: int) -> ResidencyIndex:
    """Index of blocks of 16 tokens, or of one-token pages with `min_block_tokens`."""
    found = ResidencyIndex("m", "t", **options)
    size = 1 if options else 16
    for sequence, start in enumerate(range(0, count, 256)):
        tokens = tuple(range(start * size, (start + 256) * size))
        found.apply(sequence, [StoredBlocks(tuple(range(start, start + 256)), None, tokens, size)])
    return found


def packed(found: ResidencyIndex) -> bytes:
    """Index file packed in one call, as the sidecar wrote it before saves streamed."""
    engine = {"version": "0.34.0", "process_start_time_seconds": 1500.25}
    document = versioned(RESIDENCY_STATE, {"engine": engine, "index": found.state()})
    return msgpack.packb(document, use_bin_type=True)


INDEXES = [
    pytest.param(groups, {}, id="groups"),
    pytest.param(pages, {"min_block_tokens": 4}, id="pages"),
]


@pytest.fixture
def small_writes(monkeypatch):
    """Save that writes every 2 records, so that small indexes take several writes."""
    monkeypatch.setattr(residency_state, "RECORDS_PER_WRITE", 2)


@pytest.fixture
def path(tmp_path):
    """Path of the saved index."""
    return tmp_path / "residency-state.msgpack"


def test_a_saved_index_restores_beside_the_same_engine_process(path):
    ResidencyState(path, ENGINE).save(known(0, 1))
    found = ResidencyIndex("m", "t")

    assert ResidencyState(path, ENGINE).restore(found) is True
    assert (found.snapshot()["known"], found.snapshot()["sequence"]) == (True, 1)
    assert len(found.snapshot()["groups"][0]["identities"]) == 2
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    ("engine", "content", "message"),
    [
        pytest.param(EngineIdentity("0.34.0", 1600.0), None, "another engine process", id="new"),
        pytest.param(ENGINE, b"\xc1", "unreadable msgpack", id="garbled"),
        pytest.param(ENGINE, msgpack.packb({"schema": "other"}), "schema", id="schema"),
    ],
)
def test_a_state_of_another_process_or_format_is_refused(path, engine, content, message):
    ResidencyState(path, ENGINE).save(known(0))
    if content is not None:
        path.write_bytes(content)
    found = ResidencyIndex("m", "t")

    with pytest.raises(ValueError, match=message):
        ResidencyState(path, engine).restore(found)

    assert found.snapshot()["known"] is False


def test_save_writes_only_a_known_index_with_a_new_batch(path):
    state = ResidencyState(path, ENGINE)

    state.save(ResidencyIndex("m", "t"))
    assert not path.exists()
    assert ResidencyState(path, ENGINE).restore(ResidencyIndex("m", "t")) is False

    state.save(known(0))
    path.unlink()
    state.save(known(0))
    assert not path.exists()
    state.save(known(0, 1))
    assert path.exists()


def test_a_failed_save_warns_once_and_leaves_the_index_known(tmp_path, caplog):
    state = ResidencyState(tmp_path / "missing" / "state", ENGINE)
    found = known(0)

    state.save(found)
    found.apply(1, [])
    state.save(found)

    warnings = [r for r in caplog.records if "cannot save the residency index" in r.getMessage()]
    assert (len(warnings), state.saved, found.snapshot()["known"]) == (1, None, True)


@pytest.mark.parametrize("saved", [True, False], ids=["saved", "first-write-unfinished"])
def test_restore_deletes_the_temporary_files_of_unfinished_writes(path, saved):
    if saved:
        ResidencyState(path, ENGINE).save(known(0))
    stale = path.with_name(f".{path.name}.4242.{'0' * 16}")
    stale.write_bytes(b"partial")
    other = path.with_name(f".{path.name}.notes")
    other.write_bytes(b"kept")

    assert ResidencyState(path, ENGINE).restore(ResidencyIndex("m", "t")) is saved
    assert (stale.exists(), other.exists()) == (False, True)


@pytest.mark.usefixtures("small_writes")
@pytest.mark.parametrize(("build", "options"), INDEXES)
def test_a_save_writes_the_bytes_of_one_pack_call(path, build, options):
    found = build()

    ResidencyState(path, ENGINE).save(found)

    assert path.read_bytes() == packed(found)


@pytest.mark.usefixtures("small_writes")
@pytest.mark.parametrize("writer", ["save", "one-pack"])
@pytest.mark.parametrize(("build", "options"), INDEXES)
def test_files_of_both_writers_restore_the_index(path, writer, build, options):
    found = build()
    if writer == "save":
        ResidencyState(path, ENGINE).save(found)
    else:
        path.write_bytes(packed(found))
    restored = ResidencyIndex("m", "t", **options)

    assert ResidencyState(path, ENGINE).restore(restored) is True
    assert restored.state() == found.state()


@pytest.mark.parametrize(
    ("count", "options"),
    [
        pytest.param(20_000, {}, id="blocks"),
        pytest.param(64_000, {"min_block_tokens": 64}, id="pages"),
    ],
)
def test_a_save_holds_only_references_to_the_index(path, count, options):
    found = filled(count, **options)
    tracemalloc.start()
    try:
        ResidencyState(path, ENGINE).save(found)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    # Packing the whole index in one call took 250 to 400 bytes for each block or page.
    assert peak < 64 * count + 2**20
    assert path.exists()


@pytest.mark.usefixtures("small_writes")
def test_a_save_that_fails_while_writing_keeps_the_previous_file(path, caplog):
    state = ResidencyState(path, ENGINE)
    state.save(known(0))
    unpackable = known(0, 1)
    unpackable.apply(2, [StoredBlocks((2**64,), None, (2, 2), 2)])

    state.save(unpackable)

    assert "cannot save the residency index" in caplog.text
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]
    found = ResidencyIndex("m", "t")
    assert ResidencyState(path, ENGINE).restore(found) is True
    assert found.snapshot()["sequence"] == 0
