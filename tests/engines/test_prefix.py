"""Test the prefix block identities of prompt tokens."""

from __future__ import annotations

import pytest

from narwhal.engines.prefix import (
    CacheNamespace,
    block_identities,
    non_negative_ints,
    prefix_identities,
)

NAMESPACE = CacheNamespace("m", "tokenizer")


def test_block_identities_cover_each_full_block_and_chain_from_the_parent():
    ids = block_identities(NAMESPACE, [1, 2, 3, 4, 5], 2)

    assert len(ids) == 2
    assert len(set(ids)) == 2
    assert block_identities(NAMESPACE, [1, 2, 3, 4, 9], 2) == ids
    assert block_identities(NAMESPACE, [3, 4], 2, parent=ids[0]) == ids[1:]


@pytest.mark.parametrize(
    "other",
    [
        CacheNamespace("m2", "tokenizer"),
        CacheNamespace("m", "tokenizer2"),
        CacheNamespace("m", "tokenizer", adapter="lora"),
        CacheNamespace("m", "tokenizer", cache_salt="salt"),
    ],
    ids=["model", "tokenizer", "adapter", "salt"],
)
def test_every_namespace_field_changes_the_identities(other):
    assert block_identities(other, [1, 2], 2) != block_identities(NAMESPACE, [1, 2], 2)


def test_the_block_size_changes_the_identity_of_the_same_tokens():
    assert block_identities(NAMESPACE, [1, 2], 1)[1] != block_identities(NAMESPACE, [1, 2], 2)[0]


def test_prefix_identities_hash_the_first_count_tokens_for_each_block_size():
    tokens = list(range(10))

    found = prefix_identities(NAMESPACE, tokens, 7, [2, 3])

    assert found == {
        2: block_identities(NAMESPACE, tokens[:7], 2),
        3: block_identities(NAMESPACE, tokens[:7], 3),
    }


@pytest.mark.parametrize("token", [-1, 2**64, True, 1.0], ids=["negative", "huge", "bool", "float"])
def test_an_invalid_token_id_is_rejected(token):
    with pytest.raises(ValueError, match="token IDs"):
        block_identities(NAMESPACE, [token, 1], 2)


def test_a_block_size_below_one_is_rejected():
    with pytest.raises(ValueError, match="block size"):
        prefix_identities(NAMESPACE, [1], 1, [0])


@pytest.mark.parametrize(
    ("values", "valid"), [([0, 5], True), ([], True), ([-1], False), ([True], False)]
)
def test_non_negative_ints_accepts_only_plain_non_negative_integers(values, valid):
    assert non_negative_ints(values) is valid
