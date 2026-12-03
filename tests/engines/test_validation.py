"""Tests for the producer and consumer pairs of fabric validation."""

from __future__ import annotations

import pytest

from narwhal.config import EngineSpec
from narwhal.engines.validation import pairs_of, recovery_pairs, validation_pairs
from narwhal.types import Role


def spec(iid: str, role: Role = Role.DECODE, pin: bool = False) -> EngineSpec:
    """Engine spec with a role and a pin."""
    return EngineSpec(iid, f"http://{iid}:8000", role, pin)


@pytest.mark.parametrize(
    ("producers", "consumers", "mesh", "pairs"),
    [
        (["a", "b", "c"], ["a", "b", "c"], False, [("a", "b"), ("b", "c"), ("c", "a")]),
        (["a"], ["a", "b", "c"], False, [("a", "b"), ("a", "c")]),
        (["a", "b"], ["a", "b"], True, [("a", "b"), ("b", "a")]),
        (["a"], ["a"], False, []),
    ],
    ids=["rotation", "one-producer", "mesh", "alone"],
)
def test_pairs_of_covers_every_consumer_with_a_distinct_producer(producers, consumers, mesh, pairs):
    assert pairs_of(producers, consumers, mesh) == pairs


def test_validation_pairs_follow_the_role_pins():
    specs = [spec("p", Role.PREFILL, pin=True), spec("d", Role.DECODE, pin=True), spec("f")]

    assert validation_pairs(specs) == [("p", "d"), ("f", "d"), ("p", "f")]


def test_recovery_pairs_give_an_unpinned_target_a_peer_in_each_direction():
    peers = [spec("p", Role.PREFILL, pin=True), spec("d", Role.DECODE, pin=True)]

    assert recovery_pairs(spec("t"), peers) == [("t", "d"), ("p", "t")]


@pytest.mark.parametrize(
    ("target", "named"),
    [
        (spec("t", Role.PREFILL, pin=True), "consumer"),
        (spec("t", Role.DECODE, pin=True), "producer"),
    ],
    ids=["prefill", "decode"],
)
def test_recovery_pairs_reject_a_target_without_an_eligible_peer(target, named):
    peers = [spec("t"), spec("x", Role.PREFILL if named == "consumer" else Role.DECODE, pin=True)]

    with pytest.raises(ValueError, match=f"t has no eligible fabric {named}"):
        recovery_pairs(target, peers)
