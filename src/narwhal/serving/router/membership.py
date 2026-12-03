from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

from ...config import EngineSpec


@dataclass(frozen=True)
class Membership:
    generation: int
    specs: tuple[EngineSpec, ...]
    _by_id: dict[str, EngineSpec] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.generation < 0:
            raise ValueError("membership generation must be nonnegative")
        by_id: dict[str, EngineSpec] = {}
        for spec in self.specs:
            if spec.iid in by_id:
                raise ValueError(f"duplicate engine id {spec.iid!r}")
            by_id[spec.iid] = spec
        object.__setattr__(self, "_by_id", by_id)

    @classmethod
    def initial(cls, specs: Iterable[EngineSpec]) -> Membership:
        return cls(0, tuple(specs))

    @property
    def ids(self) -> list[str]:
        return [spec.iid for spec in self.specs]

    def spec(self, iid: str) -> EngineSpec:
        return self._by_id[iid]

    def by_id(self) -> dict[str, EngineSpec]:
        return dict(self._by_id)

    def joined(self, spec: EngineSpec) -> Membership:
        if spec.iid in self._by_id:
            raise ValueError(f"engine {spec.iid!r} is already a member")
        return Membership(self.generation + 1, (*self.specs, spec))

    def left(self, iid: str) -> Membership:
        if iid not in self._by_id:
            raise ValueError(f"engine {iid!r} is not a member")
        return Membership(self.generation + 1, tuple(s for s in self.specs if s.iid != iid))

    def __contains__(self, iid: object) -> bool:
        return iid in self._by_id

    def __iter__(self) -> Iterator[EngineSpec]:
        return iter(self.specs)

    def __len__(self) -> int:
        return len(self.specs)
