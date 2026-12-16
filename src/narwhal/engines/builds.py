"""Engine builds that the router accepts, and the build that each engine runs."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

from ..config import EngineContract, EngineSpec
from .attestation import read_contract

CURRENT = "current"
NEXT = "next"
# Contract fields of the model and of the KV cache geometry, which every accepted build shares.
FIXED_FIELDS = (
    "model_architecture",
    "model_dtype",
    "kv_heads",
    "head_size",
    "hidden_layers",
    "kv_cache_dtype",
)


def fixed_change(current: EngineContract, proposed: EngineContract) -> str:
    """Refusal naming a changed model or cache-geometry field, or an empty string."""
    for name in FIXED_FIELDS:
        kept, changed = getattr(current, name), getattr(proposed, name)
        if kept != changed:
            return (
                f"contract.{name} is {changed!r}, and the next build must keep the current "
                f"build's {kept!r}"
            )
    return ""


def build_problem(
    current: EngineContract, proposed: EngineContract, attested: Collection[str] | None
) -> str:
    """Reason a contract cannot become the next build, naming the field, or an empty string."""
    if missing := proposed.missing(attested):
        return f"the next build leaves contract field(s) unset: {', '.join(missing)}"
    if change := fixed_change(current, proposed):
        return change
    if proposed == current:
        return "the next build matches the current build"
    return ""


@dataclass
class EngineBuilds:
    """Current engine build, the next build and its bound engines, and the build of each engine."""

    current: EngineContract | None
    next: EngineContract | None = None
    bound: tuple[str, ...] = ()
    on_next: set[str] = field(default_factory=set)
    # Fingerprint of the engine contract in the router's fleet file. promote leaves it unchanged.
    origin: str | None = None

    @classmethod
    def of_fleet(cls, contract: EngineContract | None) -> EngineBuilds:
        """Builds of a router that starts from the fleet file's engine contract."""
        return cls(contract, origin=None if contract is None else contract.fingerprint())

    def alternate(self, iid: str) -> EngineContract | None:
        """Next build when an engine is bound to it, or None."""
        return self.next if iid in self.bound else None

    def build(self, iid: str) -> str:
        """Build that an engine last attested: `current` or `next`."""
        return NEXT if iid in self.on_next else CURRENT

    def contract(self, build: str) -> EngineContract | None:
        """Contract of a build."""
        return self.next if build == NEXT else self.current

    def running(self, specs: Iterable[EngineSpec], build: str) -> list[EngineSpec]:
        """Engine entries of the engines whose latest attestation matched a build."""
        return [spec for spec in specs if self.build(spec.iid) == build]

    def record(self, iid: str, contract: EngineContract | None) -> bool:
        """Record the build that an engine attests, and return whether the build changed."""
        runs_next = self.next is not None and contract == self.next
        if runs_next == (iid in self.on_next):
            return False
        if runs_next:
            self.on_next.add(iid)
        else:
            self.on_next.discard(iid)
        return True

    def forget(self, iid: str) -> bool:
        """Drop the build of an engine, and return whether it ran the next build."""
        if iid not in self.on_next:
            return False
        self.on_next.discard(iid)
        return True

    def accept(self, contract: EngineContract, engines: Iterable[str]) -> None:
        """Accept a next build for the engines bound to it."""
        self.next = contract
        self.bound = tuple(engines)

    def promote(self) -> EngineContract:
        """Make the next build the current one and return it."""
        if self.next is None:
            raise ValueError("no next build is accepted")
        self.current, self.next, self.bound = self.next, None, ()
        self.on_next.clear()
        return self.current

    def withdraw(self) -> None:
        """Drop the next build."""
        self.next, self.bound = None, ()
        self.on_next.clear()

    def placement(self, members: Iterable[str]) -> dict[str, str] | None:
        """Build of each member while two builds are accepted, or None with one build."""
        if self.next is None:
            return None
        return {iid: self.build(iid) for iid in members}

    def handoff(self) -> dict[str, Any]:
        """Accepted builds in the form of the handoff's builds field."""
        return {
            "current": None if self.current is None else self.current.fields(),
            "next": None if self.next is None else self.next.fields(),
            "bound": list(self.bound),
            "on_next": sorted(self.on_next),
            "origin": self.origin,
        }

    @classmethod
    def restore(cls, raw: Any) -> EngineBuilds:
        """Accepted builds read from a state handoff."""
        if not isinstance(raw, dict) or set(raw) != {
            "current",
            "next",
            "bound",
            "on_next",
            "origin",
        }:
            raise ValueError("handoff builds must hold current, next, bound, on_next and origin")
        if raw["origin"] is not None and not isinstance(raw["origin"], str):
            raise ValueError("handoff builds origin must be null or a string")
        current = None if raw["current"] is None else read_contract(raw["current"])
        upcoming = None if raw["next"] is None else read_contract(raw["next"])
        bound, on_next = raw["bound"], raw["on_next"]
        for name, ids in (("bound", bound), ("on_next", on_next)):
            if not isinstance(ids, list) or not all(isinstance(iid, str) for iid in ids):
                raise ValueError(f"handoff builds {name} must be a list of engine IDs")
        if upcoming is None and (bound or on_next):
            raise ValueError("handoff builds bind engines without a next build")
        if upcoming is not None and (current is None or not bound):
            raise ValueError("handoff builds need a current build and bound engines")
        if not set(on_next) <= set(bound):
            raise ValueError("handoff builds name an engine on the next build that is not bound")
        return cls(current, upcoming, tuple(dict.fromkeys(bound)), set(on_next), raw["origin"])
