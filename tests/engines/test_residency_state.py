"""Tests for the saved residency index of a sidecar and its binding to one engine process."""

from __future__ import annotations

import msgpack
import pytest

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
