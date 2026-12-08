"""Router view of the prefix cache blocks resident on each engine."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..config import EngineSpec
from ..engines.attestation import ATTESTATION_PATH, RESIDENCY_PATH
from ..engines.residency import cached_prefix_blocks


@dataclass
class EngineResidency:
    """Cached prefix blocks of one engine, as last synchronized from its sidecar."""

    iid: str
    known: bool = False
    reason: str = "not yet synchronized"
    supported: bool = True
    epoch: str | None = None
    process_start_time_seconds: float | None = None
    sequence: int | None = None
    block_size: int | None = None
    groups: dict[str, tuple[str | None, int | None, set[bytes]]] = field(default_factory=dict)
    resyncs: int = 0

    def cached_prefix_blocks(self, identities: Sequence[bytes]) -> int:
        """Number of leading prompt blocks held in the cache of the engine."""
        if not self.known:
            return 0
        return cached_prefix_blocks(self.groups.values(), identities, self.block_size)

    def forget(self, reason: str, *, supported: bool = True) -> None:
        """Mark the cache contents of the engine as unknown, with the reason."""
        self.known = False
        self.supported = supported
        self.reason = reason
        self.epoch = None
        self.sequence = None
        self.groups.clear()


def _sidecar_base(spec: EngineSpec) -> str | None:
    url = spec.attestation_url
    if not url or not url.endswith(ATTESTATION_PATH):
        return None
    return url[: -len(ATTESTATION_PATH)]


class ResidencySubscriptions:
    """Residency views of every engine, kept current from the engine sidecars."""

    def __init__(self, engines: Sequence[EngineSpec]) -> None:
        self.views: dict[str, EngineResidency] = {}
        self._specs: dict[str, EngineSpec] = {}
        self.sync(engines)

    def sync(self, engines: Sequence[EngineSpec]) -> None:
        """Match the views to the engine set, with an empty view for each new or changed engine."""
        specs = {spec.iid: spec for spec in engines}
        for iid in set(self.views) - set(specs):
            del self.views[iid]
        for iid, spec in specs.items():
            previous = self._specs.get(iid)
            if iid not in self.views or (previous is not None and previous != spec):
                self.views[iid] = EngineResidency(iid)
        self._specs = specs

    def view(self, iid: str) -> EngineResidency:
        """Residency view of an engine."""
        return self.views[iid]

    def block_sizes(self) -> set[int]:
        """Cache block sizes of the engines with a known view."""
        return {view.block_size for view in self.views.values() if view.known and view.block_size}

    def match(
        self,
        identities_by_size: dict[int, list[bytes]],
        engines: Iterable[str] | None = None,
    ) -> tuple[dict[str, int], dict[str, int], dict[int, list[bytes]]]:
        """Cached prompt tokens and view sequence of each engine, with the matched identities."""
        views = (
            self.views.items()
            if engines is None
            else [(iid, self.views[iid]) for iid in engines if iid in self.views]
        )
        matched: dict[int, int] = {}
        cached: dict[str, int] = {}
        sequences: dict[str, int] = {}
        for iid, view in views:
            size = view.block_size
            if not view.known or not size or size not in identities_by_size:
                continue
            blocks = view.cached_prefix_blocks(identities_by_size[size])
            if blocks > 0:
                cached[iid] = blocks * size
                matched[size] = max(matched.get(size, 0), blocks)
                if view.sequence is not None:
                    sequences[iid] = view.sequence
        return (
            cached,
            sequences,
            {size: identities_by_size[size][:n] for size, n in matched.items()},
        )

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Residency state of each engine for the inspection routes."""
        return {
            iid: {
                "known": view.known,
                "reason": view.reason,
                "epoch": view.epoch,
                "sequence": view.sequence,
                "block_size": view.block_size,
                "resident_blocks": {key: len(group[2]) for key, group in view.groups.items()},
                "resyncs": view.resyncs,
            }
            for iid, view in self.views.items()
        }

    async def refresh(self, client: httpx.AsyncClient) -> None:
        """Update every view from the cache events or the snapshot of its sidecar."""
        await asyncio.gather(*(self._refresh_one(client, iid) for iid in self._specs))

    async def _refresh_one(self, client: httpx.AsyncClient, iid: str) -> None:
        view = self.views.get(iid)
        spec = self._specs.get(iid)
        if view is None or spec is None:
            return
        base = _sidecar_base(spec)
        if base is None:
            view.forget("engine has no attestation sidecar", supported=False)
            return
        try:
            following = view.known and view.epoch is not None and view.sequence is not None
            if following and await self._follow(client, base, view):
                return
            await self._resync(client, base, view)
        except Exception as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            detail = type(exc).__name__ if status is None else f"HTTP {status}"
            view.forget(f"residency refresh failed: {detail}")

    async def _follow(self, client: httpx.AsyncClient, base: str, view: EngineResidency) -> bool:
        """Apply the new cache events and return whether the view stayed in step."""
        response = await client.get(
            base + RESIDENCY_PATH + "/events", params={"after": view.sequence}
        )
        if response.status_code == 410:
            return False
        response.raise_for_status()
        body = response.json()
        if body["epoch"] != view.epoch:
            return False
        view.block_size = body["block_size"]
        view.reason = body.get("reason", view.reason)
        for change in body["changes"]:
            if view.sequence is None or change["sequence"] != view.sequence + 1:
                return False
            self._apply(view, change)
        return True

    async def _resync(self, client: httpx.AsyncClient, base: str, view: EngineResidency) -> None:
        """Replace a view with the full snapshot of its sidecar."""
        response = await client.get(base + RESIDENCY_PATH)
        if response.status_code == 404:
            view.forget("engine does not publish cache events", supported=False)
            return
        response.raise_for_status()
        snapshot: dict[str, Any] = response.json()
        view.resyncs += 1
        view.supported = True
        view.epoch = snapshot["epoch"]
        view.process_start_time_seconds = snapshot["process_start_time_seconds"]
        view.sequence = snapshot["sequence"]
        view.block_size = snapshot["block_size"]
        view.known = bool(snapshot["known"])
        view.reason = snapshot["reason"]
        view.groups = {
            str(group["group"]): (
                group["kind"],
                group.get("sliding_window"),
                {bytes.fromhex(i) for i in group["identities"]},
            )
            for group in snapshot["groups"]
        }

    @staticmethod
    def _apply(view: EngineResidency, change: dict[str, Any]) -> None:
        view.sequence = change["sequence"]
        if change["cleared"]:
            view.groups.clear()
        for key, delta in change["groups"].items():
            kind, window, blocks = view.groups.get(key, (None, None, set()))
            blocks.difference_update(bytes.fromhex(i) for i in delta["removed"])
            blocks.update(bytes.fromhex(i) for i in delta["stored"])
            view.groups[key] = (
                delta.get("kind", kind),
                delta.get("sliding_window", window),
                blocks,
            )
