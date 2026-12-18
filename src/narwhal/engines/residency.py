"""Index of the cache blocks resident on an engine, built from its cache events."""

from __future__ import annotations

import threading
from collections import Counter, deque
from collections.abc import Callable, Collection, Hashable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from .kv_events import (
    GPU_MEDIUM,
    CacheCleared,
    CacheEvent,
    RemovedBlocks,
    StoredBlocks,
    matched_identities,
    stored_identities,
)

MAX_RESIDENT_BLOCKS = 1_000_000
MAX_TRACKED_PAGES = 4_000_000
# The sidecar spends about 50 bytes on each retained identity, and a router that falls behind the
# retained changes reads a snapshot.
MAX_RETAINED_CHANGES = 1_000
MAX_RETAINED_CHANGE_BLOCKS = 100_000
FULL_KINDS = frozenset({None, "full_attention", "mla_attention", "sink_full_attention"})
WINDOW_KINDS = frozenset({"sliding_window", "sliding_window_mla"})
BOUNDARY_KINDS = frozenset({"mamba"})


def _typed(value: Any, kinds: type | tuple[type, ...], name: str, optional: bool = False) -> Any:
    if (value is None and optional) or (isinstance(value, kinds) and type(value) is not bool):
        return value
    raise ValueError(f"saved {name} has the wrong type")


def _records(value: Any, width: int, name: str) -> list[list[Any]]:
    if not isinstance(value, list) or not all(
        isinstance(item, list) and len(item) == width for item in value
    ):
        raise ValueError(f"saved {name} must be a list of {width}-item lists")
    return value


def _shared(shared: dict[Any, Any], value: Any) -> Any:
    return shared.setdefault(value, value)


def _count(value: Any, name: str) -> int:
    if _typed(value, int, name) < 1:
        raise ValueError(f"saved {name} must be positive")
    return int(value)


class Records:
    """Entries of one map of an index, copied as references and built into lists when read."""

    def __init__(self, entries: dict[Any, Any], build: Callable[[Any, Any], list[Any]]) -> None:
        # Two lists of references take about a third of the memory of a copy of the map.
        self._keys = list(entries)
        self._values = list(entries.values())
        self._build = build

    def __len__(self) -> int:
        return len(self._keys)

    def __iter__(self) -> Iterator[list[Any]]:
        return map(self._build, self._keys, self._values)


def _plain(value: Any) -> Any:
    if isinstance(value, Records):
        return list(value)
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


@dataclass
class _Group:
    kind: str | None
    window: int | None = None
    blocks: dict[Hashable, list[Any]] = field(default_factory=dict)
    names: Counter[bytes] = field(default_factory=Counter)

    def add(self, block_hash: Hashable, identity: bytes | None) -> None:
        entry = self.blocks.setdefault(block_hash, [identity, 0])
        if entry[0] is None and identity is not None:
            entry[0] = identity
            self.names[identity] += entry[1]
        entry[1] += 1
        if entry[0] is not None:
            self.names[entry[0]] += 1

    def discard(self, block_hash: Hashable) -> None:
        entry = self.blocks.get(block_hash)
        if entry is None:
            return
        entry[1] -= 1
        if entry[1] == 0:
            del self.blocks[block_hash]
        if entry[0] is not None:
            self.names[entry[0]] -= 1
            if self.names[entry[0]] == 0:
                del self.names[entry[0]]


@dataclass(slots=True)
class _Page:
    parent: Hashable | None
    tokens: tuple[int, ...]
    offset: int
    run_parent: Hashable | None
    extras: tuple[object, ...] | None
    copies: int = 1


def _page_record(key: Hashable, page: _Page) -> list[Any]:
    extras = None if page.extras is None else list(page.extras)
    return [key, page.parent, list(page.tokens), page.offset, page.run_parent, extras, page.copies]


class PageRuns:
    """Merger of small cache pages into runs of a minimum token count."""

    def __init__(self, min_tokens: int) -> None:
        self.min_tokens = min_tokens
        self._pages: dict[Hashable, _Page] = {}

    def __len__(self) -> int:
        return len(self._pages)

    def clear(self) -> None:
        """Forget every tracked page."""
        self._pages.clear()

    def records(self) -> Records:
        """Tracked pages as records in the form that `restore` reads."""
        return Records(self._pages, _page_record)

    def restore(self, saved: Any, shared: dict[Any, Any] | None = None) -> None:
        """Replace the tracked pages with pages that `records` returned."""
        # `shared` maps each decoded hash to the one object that the restored contents keep.
        shared = {} if shared is None else shared
        pages: dict[Hashable, _Page] = {}
        for key, parent, tokens, offset, run_parent, extras, copies in _records(saved, 7, "pages"):
            if not isinstance(tokens, list) or not all(type(t) is int for t in tokens):
                raise ValueError("saved page tokens must be integers")
            pages[_shared(shared, _typed(key, (bytes, int), "page hash"))] = _Page(
                _shared(shared, _typed(parent, (bytes, int), "page parent", optional=True)),
                tuple(tokens),
                _typed(offset, int, "page offset"),
                _shared(shared, _typed(run_parent, (bytes, int), "run parent", optional=True)),
                None if extras is None else tuple(_typed(extras, list, "page extras")),
                _count(copies, "page copies"),
            )
        self._pages = pages

    def coarsen(self, events: Sequence[CacheEvent]) -> list[CacheEvent]:
        """Rewrite page events as events for whole runs of pages."""
        out: list[CacheEvent] = []
        for event in events:
            if isinstance(event, CacheCleared):
                self._pages.clear()
                out.append(event)
            elif isinstance(event, StoredBlocks):
                out += self._store(event)
            else:
                out += self._remove(event)
        return out

    def _store(self, event: StoredBlocks) -> list[CacheEvent]:
        size = event.block_size
        if not event.complete or size >= self.min_tokens or event.medium not in (None, GPU_MEDIUM):
            return [event]
        pages = -(-self.min_tokens // size)
        if event.parent_hash is None:
            offset, run_parent = 0, None
        elif (parent := self._pages.get(event.parent_hash)) is not None:
            offset = parent.offset % pages
            run_parent = event.parent_hash if parent.offset == pages else parent.run_parent
        else:
            return []
        out: list[CacheEvent] = []
        previous = event.parent_hash
        for index, block_hash in enumerate(event.block_hashes):
            offset += 1
            page = self._pages.get(block_hash)
            if page is None:
                extras = None if event.extra_keys is None else event.extra_keys[index]
                tokens = event.token_ids[index * size : (index + 1) * size]
                self._pages[block_hash] = page = _Page(previous, tokens, offset, run_parent, extras)
            else:
                page.copies += 1
            previous = block_hash
            if offset < pages:
                continue
            run = self._run(block_hash, pages)
            if run is not None:
                tokens, extras = run
                out.append(
                    StoredBlocks(
                        (block_hash,),
                        run_parent,
                        tokens,
                        pages * size,
                        event.adapter,
                        None if extras is None else (extras,),
                        event.group,
                        event.kind,
                        event.medium,
                        event.sliding_window,
                    )
                )
            offset, run_parent = 0, block_hash
        return out

    def _run(
        self, last: Hashable, pages: int
    ) -> tuple[tuple[int, ...], tuple[object, ...] | None] | None:
        chunks: list[tuple[int, ...]] = []
        current: Hashable | None = last
        extras: tuple[object, ...] | None = None
        for _ in range(pages):
            page = self._pages.get(current) if current is not None else None
            if page is None:
                return None
            chunks.append(page.tokens)
            current, extras = page.parent, page.extras
        return tuple(t for chunk in reversed(chunks) for t in chunk), extras

    def _remove(self, event: RemovedBlocks) -> list[CacheEvent]:
        if event.medium not in (None, GPU_MEDIUM):
            return [event]
        ends: list[Hashable] = []
        for block_hash in event.block_hashes:
            page = self._pages.get(block_hash)
            if page is None:
                # A page of at least min_tokens passed through _store untracked as its own block.
                ends.append(block_hash)
                continue
            page.copies -= 1
            if page.copies == 0:
                del self._pages[block_hash]
            if page.offset == -(-self.min_tokens // len(page.tokens)):
                ends.append(block_hash)
        return [RemovedBlocks(tuple(ends), event.group, event.medium)] if ends else []


def _block_record(block_hash: Hashable, entry: list[Any]) -> list[Any]:
    return [block_hash, *entry]


def _named_record(block_hash: Hashable, identity: bytes) -> list[Any]:
    return [block_hash, identity]


@dataclass(frozen=True)
class ResidencyChanges:
    """Residency changes after a sequence number."""

    sequence: int
    block_size: int | None
    reason: str
    changes: list[dict[str, Any]]


class ResidencyIndex:
    """Resident cache blocks of an engine by prefix identity, with a bounded change history."""

    def __init__(
        self,
        model: str,
        tokenizer: str,
        *,
        max_blocks: int = MAX_RESIDENT_BLOCKS,
        max_changes: int = MAX_RETAINED_CHANGES,
        max_change_blocks: int = MAX_RETAINED_CHANGE_BLOCKS,
        min_block_tokens: int | None = None,
        max_pages: int = MAX_TRACKED_PAGES,
    ) -> None:
        self.model = model
        self.tokenizer = tokenizer
        self.max_blocks = max_blocks
        self._runs = None if min_block_tokens is None else PageRuns(min_block_tokens)
        self.max_pages = max_pages
        self._lock = threading.Lock()
        self._groups: dict[int | None, _Group] = {}
        self._named: dict[Hashable, bytes] = {}
        self._changes: deque[dict[str, Any]] = deque()
        self.max_changes = max_changes
        self.max_change_blocks = max_change_blocks
        self._change_blocks = 0
        self._touched: dict[int | None, dict[bytes, bool]] = {}
        self.known = False
        self.reason = "no cache events observed"
        self.sequence: int | None = None
        self.block_size: int | None = None
        self.current = True

    def set_current(self, current: bool) -> None:
        """Mark whether the index has caught up with the live event stream."""
        with self._lock:
            self.current = current

    def apply(self, sequence: int, events: Sequence[CacheEvent | None] | None) -> None:
        """Apply the cache events of one sequence number."""
        with self._lock:
            if self.sequence is not None and sequence <= self.sequence:
                return
            if self.sequence is None and sequence != 0:
                self._lose(f"history before sequence {sequence} is unavailable")
            elif self.sequence is not None and sequence != self.sequence + 1:
                self._lose(f"sequence gap after {self.sequence}")
            elif self.sequence is None:
                self.known = True
                self.reason = "complete event history"
            elif self.sequence == -1 and self.known:
                self.reason = "complete event history"
            self.sequence = sequence
            if events is None or any(event is None for event in events):
                self._lose(f"unreadable cache event in sequence {sequence}")
                return
            if self._runs is not None:
                events = self._runs.coarsen(cast(Sequence[CacheEvent], events))
                if len(self._runs) > self.max_pages:
                    self._lose(f"index tracks more than {self.max_pages} cache pages")
                    return
            cleared = False
            self._touched = {}
            deferred: list[StoredBlocks] = []
            for event in events:
                if isinstance(event, StoredBlocks) and not event.complete:
                    deferred.append(event)
                    continue
                if not isinstance(event, StoredBlocks):
                    for partial in deferred if self.known else ():
                        self._store(partial)
                    deferred.clear()
                if isinstance(event, CacheCleared):
                    self._reset("cache reset")
                    cleared = True
                    self._touched = {}
                elif self.known and isinstance(event, StoredBlocks):
                    self._store(event)
                elif self.known and isinstance(event, RemovedBlocks):
                    self._remove(event)
            for partial in deferred if self.known else ():
                self._store(partial)
            if self.known and sum(len(g.blocks) for g in self._groups.values()) > self.max_blocks:
                self._lose(f"index exceeds {self.max_blocks} resident blocks")
            if self.known:
                self._record(sequence, cleared)

    def _record(self, sequence: int, cleared: bool) -> None:
        groups: dict[str, dict[str, Any]] = {}
        size = 0
        for key, touched in self._touched.items():
            group = self._groups.get(key)
            names = group.names if group is not None else Counter()
            stored = [i for i, before in touched.items() if not before and names[i] > 0]
            removed = [i for i, before in touched.items() if before and names[i] == 0]
            size += len(stored) + len(removed)
            groups[str(key)] = {
                "kind": None if group is None else group.kind,
                "sliding_window": None if group is None else group.window,
                "stored": stored,
                "removed": removed,
            }
        self._touched = {}
        self._changes.append(
            {"sequence": sequence, "cleared": cleared, "groups": groups, "size": size}
        )
        self._change_blocks += size
        while len(self._changes) > 1 and (
            len(self._changes) > self.max_changes or self._change_blocks > self.max_change_blocks
        ):
            self._change_blocks -= self._changes.popleft()["size"]

    def mark_empty(self) -> None:
        """Mark the cache as empty when the engine has published no events."""
        with self._lock:
            if self.sequence is None:
                self._reset("no cache events published")
                self.sequence = -1

    def contents(self) -> dict[str, Any] | None:
        """Contents of the index with a `Records` for each map, or None while they are unknown."""
        # Only the thread that applies events may call this, and it reads the records before it
        # applies the next batch. The lock covers only the copies of the map references.
        with self._lock:
            if not self.known or self.sequence is None:
                return None
            return {
                "model": self.model,
                "tokenizer": self.tokenizer,
                "sequence": self.sequence,
                "block_size": self.block_size,
                "groups": [
                    [key, g.kind, g.window, Records(g.blocks, _block_record)]
                    for key, g in self._groups.items()
                ],
                "named": Records(self._named, _named_record),
                "pages": None if self._runs is None else self._runs.records(),
            }

    def state(self) -> dict[str, Any] | None:
        """Contents of the index as plain values for `restore`, or None while they are unknown."""
        contents = self.contents()
        return None if contents is None else _plain(contents)

    def restore(self, state: Any) -> None:
        """Load contents that `state` returned for the same engine, before any event applies."""
        if not isinstance(state, dict):
            raise ValueError("saved index must be a map")
        if (state.get("model"), state.get("tokenizer")) != (self.model, self.tokenizer):
            raise ValueError("saved index belongs to another model or engine contract")
        if (state.get("pages") is None) != (self._runs is None):
            raise ValueError("saved index belongs to another backend")
        sequence = _typed(state.get("sequence"), int, "sequence")
        if sequence < -1:
            raise ValueError("saved sequence must be -1 or more")
        block_size = state.get("block_size")
        if block_size is not None:
            _count(block_size, "block size")
        # Decoding makes an object for each occurrence of a hash, and the index keeps one per value.
        shared: dict[Any, Any] = {}
        groups: dict[int | None, _Group] = {}
        for key, kind, window, blocks in _records(state.get("groups"), 4, "groups"):
            group = _Group(
                _typed(kind, str, "group kind", optional=True),
                _typed(window, int, "sliding window", optional=True),
            )
            for block_hash, identity, copies in _records(blocks, 3, "blocks"):
                identity = _shared(shared, _typed(identity, bytes, "identity", optional=True))
                group.blocks[_shared(shared, _typed(block_hash, (bytes, int), "block hash"))] = [
                    identity,
                    _count(copies, "block copies"),
                ]
                if identity is not None:
                    group.names[identity] += copies
            groups[_typed(key, int, "group", optional=True)] = group
        if sum(len(group.blocks) for group in groups.values()) > self.max_blocks:
            raise ValueError(f"saved index has more than {self.max_blocks} resident blocks")
        named = {
            _shared(shared, _typed(block_hash, (bytes, int), "block hash")): _shared(
                shared, _typed(identity, bytes, "identity")
            )
            for block_hash, identity in _records(state.get("named"), 2, "names")
        }
        with self._lock:
            if self.sequence is not None:
                raise ValueError("the index has applied cache events")
            if self._runs is not None:
                self._runs.restore(state["pages"], shared)
                if len(self._runs) > self.max_pages:
                    self._runs.clear()
                    raise ValueError(f"saved index tracks more than {self.max_pages} cache pages")
            self._groups, self._named = groups, named
            self.sequence, self.block_size = sequence, block_size
            self.known = True
            self.reason = f"restored at sequence {sequence}"

    def lose(self, reason: str) -> None:
        """Mark the residency as unknown until the next cache reset."""
        with self._lock:
            self._lose(reason)

    def _lose(self, reason: str) -> None:
        self._clear()
        if self._runs is not None:
            self._runs.clear()
        self.known = False
        self.reason = f"{reason}; waiting for a cache reset"

    def _reset(self, reason: str) -> None:
        self._clear()
        self.known = True
        self.reason = reason

    def _clear(self) -> None:
        self._groups.clear()
        self._named.clear()
        self._changes.clear()
        self._change_blocks = 0

    def _touch(self, key: int | None, group: _Group, identity: bytes | None) -> None:
        touched = self._touched.setdefault(key, {})
        if identity is not None and identity not in touched:
            touched[identity] = group.names[identity] > 0

    @staticmethod
    def _gpu(medium: str | None) -> bool:
        return medium is None or medium == GPU_MEDIUM

    def _store(self, event: StoredBlocks) -> None:
        if not self._gpu(event.medium):
            return
        if self.block_size is None:
            self.block_size = event.block_size
        elif event.block_size != self.block_size:
            self._lose(
                f"cache group {event.group} reports block size {event.block_size}, "
                f"other groups {self.block_size}"
            )
            return
        group = self._groups.setdefault(event.group, _Group(event.kind, event.sliding_window))
        self._touched.setdefault(event.group, {})
        if event.complete:
            parent = None if event.parent_hash is None else self._named.get(event.parent_hash)
            identities: Sequence[bytes | None] | None = stored_identities(
                event, self.model, self.tokenizer, parent
            )
            if identities is None:
                identities = [None] * len(event.block_hashes)
        else:
            identities = matched_identities(event, self._named)
        for block_hash, identity in zip(event.block_hashes, identities, strict=True):
            self._touch(event.group, group, identity)
            group.add(block_hash, identity)
            if identity is not None:
                self._named[block_hash] = identity

    def _remove(self, event: RemovedBlocks) -> None:
        if not self._gpu(event.medium):
            return
        groups = (
            list(self._groups.items())
            if event.group is None
            else [(event.group, self._groups[event.group])]
            if event.group in self._groups
            else []
        )
        for block_hash in event.block_hashes:
            for key, group in groups:
                if block_hash in group.blocks:
                    self._touch(key, group, group.blocks[block_hash][0])
                    group.discard(block_hash)
            if all(block_hash not in g.blocks for g in self._groups.values()):
                self._named.pop(block_hash, None)

    def snapshot(self) -> dict[str, Any]:
        """Resident identities of each cache group, with the sequence of the latest event."""
        with self._lock:
            groups = []
            if self.known:
                for key, group in sorted(self._groups.items(), key=lambda item: str(item[0])):
                    groups.append(
                        {
                            "group": key,
                            "kind": group.kind,
                            "sliding_window": group.window,
                            "identities": [i.hex() for i in group.names],
                            "unnamed": sum(
                                1 for entry in group.blocks.values() if entry[0] is None
                            ),
                        }
                    )
            if not self.current and self.known:
                return {
                    "known": False,
                    "reason": "replaying buffered history",
                    "sequence": self.sequence,
                    "block_size": self.block_size,
                    "groups": [],
                }
            return {
                "known": self.known,
                "reason": self.reason,
                "sequence": self.sequence,
                "block_size": self.block_size,
                "groups": groups,
            }

    def changes_after(self, sequence: int) -> ResidencyChanges | None:
        """Changes after a sequence number, or None when the reader needs a new snapshot."""
        with self._lock:
            if not self.known or not self.current or self.sequence is None:
                return None
            if sequence > self.sequence:
                return None
            if sequence == self.sequence:
                return ResidencyChanges(self.sequence, self.block_size, self.reason, [])
            retained = list(self._changes)
            if not retained or retained[0]["sequence"] > sequence + 1:
                return None
            changes = [
                {
                    "sequence": c["sequence"],
                    "cleared": c["cleared"],
                    "groups": {
                        key: {
                            **delta,
                            "stored": [i.hex() for i in delta["stored"]],
                            "removed": [i.hex() for i in delta["removed"]],
                        }
                        for key, delta in c["groups"].items()
                    },
                }
                for c in retained
                if c["sequence"] > sequence
            ]
            return ResidencyChanges(self.sequence, self.block_size, self.reason, changes)

    def cached_prefix_blocks(self, identities: Sequence[bytes]) -> int:
        """Number of leading blocks of a prefix that the engine holds."""
        with self._lock:
            if not self.known or not self.current:
                return 0
            groups = [(g.kind, g.window, set(g.names)) for g in self._groups.values()]
            block_size = self.block_size
        return cached_prefix_blocks(groups, identities, block_size)


def cached_prefix_blocks(
    groups: Iterable[tuple[str | None, int | None, Collection[bytes | None]]],
    identities: Sequence[bytes],
    block_size: int | None,
) -> int:
    """Number of leading blocks of a prefix that every cache group can serve."""
    groups = list(groups)
    if not groups or any(
        kind not in FULL_KINDS | WINDOW_KINDS | BOUNDARY_KINDS
        or (kind in WINDOW_KINDS and (not window or not block_size))
        for kind, window, _ in groups
    ):
        return 0
    full = [blocks for kind, _, blocks in groups if kind in FULL_KINDS]
    windows = [
        (blocks, -(-(window - 1) // block_size))
        for kind, window, blocks in groups
        if kind in WINDOW_KINDS and window and block_size
    ]
    boundary = [blocks for kind, _, blocks in groups if kind in BOUNDARY_KINDS]
    limit = len(identities)
    for blocks in full:
        count = 0
        while count < limit and identities[count] in blocks:
            count += 1
        limit = count
    if not windows:
        for count in range(limit, 0, -1):
            if all(identities[count - 1] in blocks for blocks in boundary):
                return count
        return 0
    runs = [0] * len(windows)
    best = 0
    for count, identity in enumerate(identities[:limit], start=1):
        for index, (blocks, _) in enumerate(windows):
            runs[index] = runs[index] + 1 if identity in blocks else 0
        if all(identity in blocks for blocks in boundary) and all(
            run >= min(count, needed) for run, (_, needed) in zip(runs, windows, strict=True)
        ):
            best = count
    return best
