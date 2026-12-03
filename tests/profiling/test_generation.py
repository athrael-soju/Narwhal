"""Tests for reading engine generations and checking profiles against them."""

from __future__ import annotations

import pytest

from narwhal.config import EngineSpec
from narwhal.engines.attestation import launch_digest
from narwhal.profiling.generation import (
    AttestationMismatch,
    profile_generation_problems,
    read_generation,
)
from narwhal.profiling.model import Profile, nominal_profile
from narwhal.profiling.store import ProfileStore

from .conftest import COMPLETE_CONTRACT, NOMINAL, fleet_config, measured

LAUNCH = {"args": ["--max-model-len", "4096"], "launch_sha256": "f" * 64}


@pytest.mark.anyio
async def test_read_generation_digests_the_process_identity_without_a_contract(tmp_path, engines):
    cfg = fleet_config(tmp_path)

    generation = await read_generation(cfg, cfg.engines[0], transport=engines.transport)

    assert generation.digest == engines.digest("e0")
    assert generation.process_digest == generation.digest
    assert generation.process_start_time_seconds == 1000.0


@pytest.mark.anyio
@pytest.mark.parametrize(("launch", "bound"), [(LAUNCH, "launch"), (None, "attestation")])
async def test_read_generation_binds_a_contract_fleet_to_its_verified_attestation(
    tmp_path, engines, launch, bound
):
    cfg = fleet_config(tmp_path, engine_contract=COMPLETE_CONTRACT)
    engines.attest("e0", launch)
    payload = engines["e0"].attestation

    generation = await read_generation(cfg, cfg.engines[0], transport=engines.transport)

    expected = (
        launch_digest(COMPLETE_CONTRACT.fields(), LAUNCH)
        if bound == "launch"
        else payload["attestation_digest"]
    )
    assert generation.digest == expected
    assert generation.process_digest == payload["attestation_digest"]
    assert generation.document == payload


@pytest.mark.anyio
async def test_read_generation_rejects_an_attestation_that_breaks_the_contract(tmp_path, engines):
    cfg = fleet_config(tmp_path, engine_contract=COMPLETE_CONTRACT)
    engines.attest("e0", model_dtype="float16")

    with pytest.raises(AttestationMismatch, match=r"^e0: attestation: contract\.model_dtype"):
        await read_generation(cfg, cfg.engines[0], transport=engines.transport)


@pytest.mark.anyio
async def test_read_generation_needs_an_attestation_url_under_a_contract(tmp_path, engines):
    cfg = fleet_config(tmp_path, engine_contract=COMPLETE_CONTRACT)
    cfg.engines[0] = EngineSpec("e0", "http://e0:8000")

    with pytest.raises(ValueError, match="e0: attestation_url"):
        await read_generation(cfg, cfg.engines[0], transport=engines.transport)


@pytest.fixture
def store(tmp_path) -> ProfileStore:
    """Empty profile store in the test directory."""
    return ProfileStore(tmp_path / "profiles.json", load=False)


def test_generation_problems_need_a_profile_for_the_engine(store):
    problems = profile_generation_problems(store, "e0", "sha256:live", contract=False)
    assert problems == ["e0 has no loaded profile; reprofile before admission"]


@pytest.mark.parametrize(
    ("digest", "problem"),
    [(None, "no generation evidence"), ("sha256:" + "1" * 64, "differs from the live engine")],
    ids=["no-evidence", "stale"],
)
def test_generation_problems_name_a_profile_from_another_generation(store, digest, problem):
    store.put(Profile(**measured(generation_digest=digest)))
    store.put(Profile(**measured("e1")))

    problems = profile_generation_problems(store, "e0", "sha256:" + "0" * 64, contract=False)

    assert len(problems) == 1
    assert problems[0].startswith("e0 ")
    assert problem in problems[0]


def test_generation_problems_pass_a_matching_profile(store):
    store.put(Profile(**measured()))
    assert profile_generation_problems(store, "e0", "sha256:" + "0" * 64, contract=True) == []


@pytest.mark.parametrize(("contract", "problems"), [(False, 0), (True, 1)])
def test_a_nominal_profile_passes_the_generation_check_unless_a_contract_refuses_it(
    store, contract, problems
):
    store.put(nominal_profile("e0", **NOMINAL))
    found = profile_generation_problems(store, "e0", "sha256:live", contract=contract)
    assert len(found) == problems
    assert all("e0 has a nominal profile" in problem for problem in found)
