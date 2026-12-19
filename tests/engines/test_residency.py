"""Tests for the residency index, its change history and cached prefix lengths."""

from __future__ import annotations

import threading
from collections.abc import Iterator

import pytest

from narwhal.engines.kv_events import CacheCleared, RemovedBlocks, StoredBlocks
from narwhal.engines.prefix import CacheNamespace, block_identities
from narwhal.engines.residency import Records, ResidencyIndex, cached_prefix_blocks

NAMESPACE = CacheNamespace("m", "t")
TOKENS = (1, 2, 3, 4)
IDS = block_identities(NAMESPACE, TOKENS, 2)


def store(hashes=(11, 12), tokens=TOKENS, size=2, **fields) -> StoredBlocks:
    """Stored event of two blocks of two tokens."""
    return StoredBlocks(tuple(hashes), fields.pop("parent", None), tuple(tokens), size, **fields)


def index(*batches, **options) -> ResidencyIndex:
    """Residency index with one batch of events applied for each sequence."""
    found = ResidencyIndex("m", "t", **options)
    for sequence, events in enumerate(batches):
        found.apply(sequence, events)
    return found


def resident(found: ResidencyIndex) -> list[str]:
    """Resident identities in the snapshot of an index."""
    return [i for group in found.snapshot()["groups"] for i in group["identities"]]


def test_an_index_without_events_is_unknown():
    snapshot = ResidencyIndex("m", "t").snapshot()

    assert (snapshot["known"], snapshot["reason"], snapshot["groups"]) == (
        False,
        "no cache events observed",
        [],
    )


def test_a_complete_history_names_the_stored_blocks():
    snapshot = index([store(kind="full_attention")]).snapshot()

    assert (snapshot["known"], snapshot["sequence"], snapshot["block_size"]) == (True, 0, 2)
    assert snapshot["groups"] == [
        {
            "group": None,
            "kind": "full_attention",
            "sliding_window": None,
            "identities": [i.hex() for i in IDS],
            "unnamed": 0,
        }
    ]


@pytest.mark.parametrize(
    ("build", "reason"),
    [
        pytest.param(lambda: index(), "history before sequence 2", id="late-start"),
        pytest.param(lambda: index([]), "sequence gap after 0", id="gap"),
    ],
)
def test_missing_history_makes_residency_unknown_until_a_cache_reset(build, reason):
    found = build()
    found.apply(2, [store()])

    assert (found.snapshot()["known"], reason in found.snapshot()["reason"]) == (False, True)
    assert resident(found) == []

    found.apply(3, [CacheCleared(), store()])

    assert (found.snapshot()["known"], found.snapshot()["reason"]) == (True, "cache reset")
    assert resident(found) == [i.hex() for i in IDS]


@pytest.mark.parametrize(
    ("events", "options", "reason"),
    [
        pytest.param(None, {}, "unreadable cache event", id="undecodable"),
        pytest.param([store(), None], {}, "unreadable cache event", id="unreadable-event"),
        pytest.param(
            [store(group=0), store((21,), (1, 2, 3, 4), 4, group=1)],
            {},
            "block size 4",
            id="block-sizes",
        ),
        pytest.param([store()], {"max_blocks": 1}, "1 resident blocks", id="too-many"),
    ],
)
def test_a_bad_batch_makes_residency_unknown(events, options, reason):
    found = index([], **options)

    found.apply(1, events)

    assert found.snapshot()["known"] is False
    assert reason in found.snapshot()["reason"]


def test_an_old_sequence_is_ignored():
    found = index([store()])

    found.apply(0, [CacheCleared()])

    assert resident(found) == [i.hex() for i in IDS]


def test_an_empty_replay_buffer_starts_a_known_empty_history():
    found = ResidencyIndex("m", "t")

    found.mark_empty()
    empty = found.snapshot()
    found.apply(0, [store()])

    assert (empty["known"], empty["reason"], empty["sequence"]) == (
        True,
        "no cache events published",
        -1,
    )
    assert found.snapshot()["reason"] == "complete event history"


@pytest.mark.parametrize(
    ("events", "unnamed"),
    [
        pytest.param([store(parent=99)], 2, id="unknown-parent"),
        pytest.param([store(medium="CPU")], 0, id="off-gpu"),
    ],
)
def test_blocks_without_a_named_parent_or_off_the_gpu_carry_no_identity(events, unnamed):
    groups = index(events).snapshot()["groups"]

    assert sum(group["unnamed"] for group in groups) == unnamed
    assert resident(index(events)) == []


def test_a_partial_group_takes_names_from_a_complete_group_of_the_same_batch():
    mamba = store((12,), kind="mamba", group=1)

    groups = index([mamba, store(group=0)]).snapshot()["groups"]

    assert groups[1]["identities"] == [IDS[1].hex()]


def test_a_block_stays_resident_until_every_copy_is_removed():
    found = index([store()], [store()], [RemovedBlocks((11, 12))])

    assert resident(found) == [i.hex() for i in IDS]

    found.apply(3, [RemovedBlocks((11, 12), group=None, medium="GPU")])

    assert resident(found) == []


def test_changes_after_lists_the_stored_and_removed_identities_per_batch():
    found = index([store()], [RemovedBlocks((12,), group=5)], [RemovedBlocks((12,))])

    result = found.changes_after(0)

    assert result.sequence == 2
    assert result.changes[0]["groups"] == {}
    assert result.changes[1]["groups"]["None"]["removed"] == [IDS[1].hex()]
    assert found.changes_after(-1).changes[0]["groups"]["None"]["stored"] == [i.hex() for i in IDS]
    assert found.changes_after(2).changes == []


def test_changes_after_is_none_when_the_caller_must_read_a_snapshot():
    found = index([store()], [store((13,), (5, 6))], [CacheCleared()], max_changes=1)

    assert found.changes_after(0) is None
    assert found.changes_after(5) is None
    assert found.changes_after(1).changes[0]["cleared"] is True
    assert index().changes_after(0) is None


@pytest.mark.parametrize(
    ("blocks", "batches", "kept"),
    [
        pytest.param(1, 1_500, 1_000, id="batch-limit"),
        pytest.param(100, 1_000, 100_000 // (2 * 100), id="identity-limit"),
    ],
)
def test_change_history_drops_oldest_batches_past_limits(blocks, batches, kept):
    found = ResidencyIndex("m", "t")
    for sequence in range(batches):
        evicted = RemovedBlocks(tuple(range((sequence - 1) * blocks, sequence * blocks)))
        new = tuple(range(sequence * blocks, (sequence + 1) * blocks))
        found.apply(sequence, [evicted, store(new, (sequence,) * 2 * blocks)])
    first = batches - kept

    assert found.changes_after(first - 1) is not None
    assert found.changes_after(first - 2) is None


def test_a_replaying_index_reports_unknown_and_serves_no_prefix():
    found = index([store()])

    found.set_current(False)

    assert (found.snapshot()["known"], found.snapshot()["reason"]) == (
        False,
        "replaying buffered history",
    )
    assert (found.changes_after(0), found.cached_prefix_blocks(IDS)) == (None, 0)
    found.set_current(True)
    assert found.cached_prefix_blocks([*IDS, b"x"]) == 2


def test_short_pages_publish_as_blocks_of_the_minimum_token_count():
    pages = store((1, 2, 3, 4), (1, 2, 3, 4, 5, 6, 7, 8), size=2)
    found = index([pages], min_block_tokens=4)

    assert found.snapshot()["block_size"] == 4
    assert resident(found) == [
        i.hex() for i in block_identities(NAMESPACE, [1, 2, 3, 4, 5, 6, 7, 8], 4)
    ]

    found.apply(1, [RemovedBlocks((4,))])

    assert len(resident(found)) == 1


def test_an_evicted_page_of_the_minimum_token_count_leaves_the_index():
    tokens = tuple(range(128))
    ids = block_identities(NAMESPACE, tokens, 64)
    found = index([store((1, 2), tokens, size=64, medium="GPU")], min_block_tokens=64)

    found.apply(1, [RemovedBlocks((2,), medium="GPU")])

    assert resident(found) == [ids[0].hex()]
    assert found.changes_after(0).changes[0]["groups"]["None"]["removed"] == [ids[1].hex()]
    assert found.cached_prefix_blocks(ids) == 1


def test_pages_continue_a_run_across_store_events():
    first = store((1,), (1, 2), size=2)
    second = store((2, 3, 4), (3, 4, 5, 6, 7, 8), size=2, parent=1)

    found = index([first, second], min_block_tokens=4)

    assert resident(found) == [
        i.hex() for i in block_identities(NAMESPACE, [1, 2, 3, 4, 5, 6, 7, 8], 4)
    ]


def test_pages_under_an_unknown_parent_stay_unpublished():
    found = index([store((5, 6), (1, 2, 3, 4), size=2, parent=99)], min_block_tokens=4)

    assert found.snapshot()["groups"] == []


def test_too_many_tracked_pages_make_residency_unknown():
    found = index([store((1, 2, 3), (1, 2, 3, 4, 5, 6), size=2)], min_block_tokens=4, max_pages=2)

    assert "2 cache pages" in found.snapshot()["reason"]


@pytest.mark.parametrize(
    ("history", "later", "options", "blocks"),
    [
        pytest.param(
            [[store()], [store()], [store((13,), (5, 6), parent=12)]],
            [RemovedBlocks((11, 12)), store((14,), (7, 8), parent=13)],
            {},
            ((1, 2, 3, 4, 5, 6, 7, 8), 2),
            id="blocks",
        ),
        pytest.param(
            [
                [store((1, 2, 3, 4), (1, 2, 3, 4, 5, 6, 7, 8), size=2)],
                [store((5,), (9, 10), size=2, parent=4)],
            ],
            [store((6,), (11, 12), size=2, parent=5)],
            {"min_block_tokens": 4},
            (tuple(range(1, 13)), 4),
            id="pages",
        ),
    ],
)
def test_a_restored_index_continues_from_the_saved_contents(history, later, options, blocks):
    saved = index(*history, **options)
    restored = ResidencyIndex("m", "t", **options)

    restored.restore(saved.state())
    for found in (saved, restored):
        found.apply(len(history), later)

    assert sorted(resident(restored)) == sorted(resident(saved))
    expected = [i.hex() for i in block_identities(NAMESPACE, *blocks)]
    assert sorted(resident(restored)) == sorted(expected)
    assert (restored.snapshot()["known"], restored.snapshot()["sequence"]) == (True, len(history))
    assert restored.snapshot()["reason"] == f"restored at sequence {len(history) - 1}"


@pytest.mark.parametrize(
    ("edit", "options", "message"),
    [
        pytest.param({"model": "other"}, {}, "another model", id="model"),
        pytest.param({}, {"min_block_tokens": 4}, "another backend", id="backend"),
        pytest.param({}, {"max_blocks": 1}, "more than 1 resident blocks", id="too-many"),
        pytest.param({"sequence": -2}, {}, "-1 or more", id="sequence"),
        pytest.param({"named": [[11, "x"]]}, {}, "wrong type", id="identity"),
        pytest.param({"groups": [[None, None, None, [[11, None, 0]]]]}, {}, "positive", id="zero"),
        pytest.param({"groups": [[None, None]]}, {}, "4-item lists", id="group-shape"),
    ],
)
def test_restore_refuses_contents_it_cannot_use(edit, options, message):
    found = ResidencyIndex("m", "t", **options)

    with pytest.raises(ValueError, match=message):
        found.restore({**index([store()]).state(), **edit})

    assert found.snapshot()["known"] is False


def test_only_a_known_index_saves_and_only_an_empty_index_restores():
    lost = index([])
    lost.apply(2, [store()])

    assert (ResidencyIndex("m", "t").state(), lost.state()) == (None, None)
    with pytest.raises(ValueError, match="applied cache events"):
        index([store()]).restore(index([store()]).state())


def test_a_reader_waits_only_while_the_saved_contents_are_copied(monkeypatch):
    found = index([store((1, 2, 3, 4), (1, 2, 3, 4, 5, 6, 7, 8), size=2)], min_block_tokens=4)
    building, release = threading.Event(), threading.Event()
    build = Records.__iter__

    def paused(records: Records) -> Iterator[list]:
        building.set()
        release.wait(5)
        return build(records)

    monkeypatch.setattr(Records, "__iter__", paused)
    saved: list[dict | None] = []
    saver = threading.Thread(target=lambda: saved.append(found.state()))
    saver.start()
    building.wait(5)
    reader = threading.Thread(target=found.snapshot)
    reader.start()
    reader.join(1)
    blocked = reader.is_alive()
    release.set()
    saver.join(5)
    reader.join(5)
    restored = ResidencyIndex("m", "t", min_block_tokens=4)
    restored.restore(saved[0])

    assert blocked is False
    assert sorted(resident(restored)) == sorted(resident(found))


A, B, C, D = b"a", b"b", b"c", b"d"


@pytest.mark.parametrize(
    ("groups", "block_size", "count"),
    [
        pytest.param([], 2, 0, id="no-groups"),
        pytest.param([(None, None, {A, B})], 2, 2, id="full"),
        pytest.param([("full_attention", None, {A, C, D})], 2, 1, id="full-gap"),
        pytest.param([("chunked_local", None, {A, B, C, D})], 2, 0, id="unknown-kind"),
        pytest.param([("sliding_window", None, {A})], 2, 0, id="window-without-size"),
        pytest.param([(None, None, {A, B, C}), ("mamba", None, {B})], 2, 2, id="boundary"),
        pytest.param(
            [(None, None, {A, B, C, D}), ("sliding_window", 5, {C, D})], 2, 4, id="window"
        ),
        pytest.param(
            [(None, None, {A, B, C, D}), ("sliding_window", 5, {B, D})], 2, 0, id="window-gap"
        ),
    ],
)
def test_cached_prefix_blocks_applies_each_group_kind_rule(groups, block_size, count):
    assert cached_prefix_blocks(groups, [A, B, C, D], block_size) == count
