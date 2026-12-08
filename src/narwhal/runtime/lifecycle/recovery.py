"""Choice of the engines that return to service first when every engine is ejected."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import permutations
from typing import TYPE_CHECKING

from ...engines.validation import can_consume, can_produce
from ...types import Role

if TYPE_CHECKING:
    from ...serving.router.routing import NarwhalRouter


@dataclass(frozen=True)
class RecoveryGroup:
    """Engines to validate together, and the role changes that they need first."""

    engines: tuple[str, ...]
    roles: dict[str, Role] = field(default_factory=dict)
    pair: tuple[str, ...] = ()


def serving_pairs(router: NarwhalRouter, engines: list[str]) -> list[RecoveryGroup]:
    """Pairs of engines that can serve prefill and decode, with the fewest role changes first."""
    specs = router.membership.by_id()
    instances = router.monitor.instances
    bound = router.scheduler.availability.roles_bound
    pairs: dict[tuple[str, ...], RecoveryGroup] = {}
    for source, target in permutations(engines, 2):
        roles = {}
        if bound:
            wanted = {source: Role.PREFILL, target: Role.DECODE}
            roles = {iid: role for iid, role in wanted.items() if instances[iid].role is not role}
            if roles and not router.scheduler.roles.can_assign(roles):
                continue
        elif not (can_produce(specs[source]) and can_consume(specs[target])):
            continue
        key = tuple(sorted((source, target)))
        if key not in pairs or len(roles) < len(pairs[key].roles):
            pairs[key] = RecoveryGroup((source, target), roles, key)

    def cost(group: RecoveryGroup) -> tuple[int, int]:
        moved = [instances[iid] for iid in group.roles]
        return len(moved), sum(len(inst.prefill) + len(inst.decode) for inst in moved)

    return sorted(pairs.values(), key=cost)


def next_group(router: NarwhalRouter, healthy: Iterable[str]) -> RecoveryGroup | None:
    """Next group of the healthy engines: all of them, then each pair, then another round."""
    engines = [iid for iid in healthy if iid in router.membership]
    if len(router.membership) == 1:
        return RecoveryGroup(tuple(engines)) if engines else None
    pairs = serving_pairs(router, engines)
    if not pairs:
        return None
    lifecycle = router.lifecycle
    groups = [RecoveryGroup(tuple(engines), pairs[0].roles), *pairs]
    if all(group.pair in lifecycle.recovery_tried for group in groups):
        lifecycle.recovery_tried.clear()
        lifecycle.recovery_rounds += 1
    tried = lifecycle.recovery_tried
    used = Counter(iid for pair in tried for iid in pair)
    return min(
        [group for group in groups if group.pair not in tried],
        key=lambda group: sum(used[iid] for iid in group.pair),
    )
