"""Tests for accepted engine builds, their handoff record and attestation against the next build."""

from __future__ import annotations

import dataclasses

import pytest

from narwhal.engines.attestation import make_attestation, verify_attestation
from narwhal.engines.builds import NEXT, EngineBuilds, build_problem

LAYOUT = {
    "transfer_version": "1",
    "connector_version": 1,
    "model_architecture": "TestForCausalLM",
    "model_dtype": "bfloat16",
    "kv_heads": 8,
    "head_size": 128,
    "hidden_layers": 32,
    "attention_backend": "FLASH_ATTN",
    "kv_cache_dtype": "auto",
    "cross_layers_blocks": False,
    "hybrid_kv_cache_manager": False,
    "kv_role": "kv_both",
    "transfer_mode": "push",
    "speculative_config": "none",
}


@pytest.fixture
def complete(contract):
    """Test contract with every field set."""
    return dataclasses.replace(contract, **LAYOUT)


@pytest.fixture
def upgrade(contract):
    """Next build of the test contract with a newer engine version."""
    return dataclasses.replace(contract, engine_version="1.3.0")


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"kv_heads": 4}, "contract.kv_heads is 4"),
        ({"model_dtype": "float16"}, "contract.model_dtype"),
        ({}, "matches the current build"),
        ({"attention_backend": ""}, "unset: attention_backend"),
    ],
    ids=["cache-geometry", "model", "same", "unset"],
)
def test_build_problem_names_field(complete, change, match):
    proposed = dataclasses.replace(complete, **change)

    assert match in build_problem(complete, proposed, None)


def test_build_problem_allows_engine_version(complete):
    proposed = dataclasses.replace(complete, engine_version="1.3.0", attention_backend="FLASHINFER")

    assert build_problem(complete, proposed, None) == ""


def test_builds_round_trip_handoff(contract, upgrade):
    builds = EngineBuilds.of_fleet(contract)
    builds.accept(upgrade, ["e2", "e3"])
    builds.record("e2", upgrade)

    restored = EngineBuilds.restore(builds.handoff())

    assert restored == builds
    assert restored.build("e2") == NEXT
    assert restored.placement(["e0", "e2"]) == {"e0": "current", "e2": "next"}


def test_restore_refuses_unbound_engine_on_next(contract, upgrade):
    builds = EngineBuilds.of_fleet(contract)
    builds.accept(upgrade, ["e2"])
    saved = builds.handoff() | {"on_next": ["e9"]}

    with pytest.raises(ValueError, match="not bound"):
        EngineBuilds.restore(saved)


def test_next_build_attestation_passes_only_with_alternate(document, contract, upgrade, identity):
    live = dataclasses.replace(identity, version=upgrade.engine_version)
    payload = make_attestation(dataclasses.replace(document, contract=upgrade), live)

    assert verify_attestation(payload, contract, live, alternate=upgrade) == []
    assert verify_attestation(payload, contract, live) == [
        "contract.engine_version is '1.3.0', expected '1.2.3'"
    ]
