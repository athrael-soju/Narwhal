"""Test engine set checks against the profile store and the calibration."""

from __future__ import annotations

import json

import pytest

from narwhal.profiling.membership import check_engine_set, engine_set_problem, generation_problems
from narwhal.profiling.model import Profile, nominal_profile
from narwhal.profiling.store import ProfileStore

from .conftest import COMPLETE_CONTRACT, NOMINAL, calibration_document, fleet_config, measured


@pytest.fixture
def cfg(tmp_path):
    """Fleet of engines e0 and e1 without an engine contract."""
    return fleet_config(tmp_path)


@pytest.fixture
def stored(cfg, engines):
    """Store profiles bound to each engine's live generation."""

    def store(*iids: str) -> ProfileStore:
        profiles = ProfileStore(cfg.profiles_path, load=False)
        for iid in iids:
            profiles.put(Profile(**measured(iid, generation_digest=engines.digest(iid))))
        return profiles

    return store


def test_engine_set_problem_accepts_exactly_the_configured_engines(stored):
    assert engine_set_problem(stored("e0", "e1"), ["e0", "e1"], "configured") is None


def test_engine_set_problem_names_missing_and_unconfigured_engines(stored):
    problem = engine_set_problem(stored("e0", "e2"), ["e0", "e1"], "configured")
    assert "no profile for e1" in problem
    assert "stale profiles for unconfigured engines: e2" in problem
    assert "exactly the configured engine set" in problem


def test_engine_set_problem_allows_extra_engines_outside_an_inexact_set(stored):
    store = stored("e0", "e2")
    assert engine_set_problem(store, ["e0"], "proposed", exact=False) is None
    problem = engine_set_problem(store, ["e0", "e1"], "proposed", exact=False)
    assert "no profile for e1" in problem
    assert "every engine in the proposed set" in problem
    assert "e2" not in problem


def test_engine_set_problem_names_engines_outside_another_set(stored):
    problem = engine_set_problem(stored("e0", "e2"), ["e0"], "joining")
    assert "engines outside the joining set: e2" in problem
    assert "the joining fleet" in problem


@pytest.mark.anyio
async def test_generation_problems_pass_profiles_of_the_live_generation(cfg, stored, engines):
    store = stored("e0", "e1")
    assert await generation_problems(cfg, store, cfg.engines, transport=engines.transport) == []


@pytest.mark.anyio
async def test_generation_problems_name_a_restarted_engine_once(cfg, stored, engines):
    store = stored("e0", "e1")
    engines["e1"].start = 2000.0

    problems = await generation_problems(cfg, store, cfg.engines, transport=engines.transport)

    assert problems == [
        "e1 profile generation differs from the live engine; reprofile before admission"
    ]


@pytest.mark.anyio
async def test_generation_problems_name_an_unreadable_engine(cfg, stored, engines):
    engines["e0"].statuses["/metrics"] = 503
    problems = await generation_problems(
        cfg, stored("e0"), cfg.engines, transport=engines.transport
    )
    assert len(problems) == 1
    assert problems[0].startswith("e0 profile generation unreadable")


@pytest.mark.anyio
async def test_generation_problems_skip_an_engine_with_only_a_nominal_profile(cfg, engines):
    store = ProfileStore(cfg.profiles_path, load=False)
    store.put(nominal_profile("e0", **NOMINAL))

    problems = await generation_problems(cfg, store, cfg.engines, transport=engines.transport)

    assert problems == []
    assert engines["e0"].requests == []


@pytest.mark.anyio
async def test_generation_problems_refuse_a_nominal_profile_under_a_contract(tmp_path, engines):
    cfg = fleet_config(tmp_path, engine_contract=COMPLETE_CONTRACT)
    store = ProfileStore(cfg.profiles_path, load=False)
    store.put(nominal_profile("e0", **NOMINAL))

    problems = await generation_problems(cfg, store, cfg.engines[:1], transport=engines.transport)

    assert problems == ["e0 has a nominal profile; engine_contract requires a measured one"]


@pytest.mark.anyio
async def test_check_engine_set_passes_a_profiled_and_calibrated_set(cfg, stored, engines):
    stored("e0", "e1")
    cfg.first_token_calibration_path = cfg.profiles_path.with_name("calibration.json")
    document = calibration_document(cfg, engines)
    cfg.first_token_calibration_path.write_text(json.dumps(document))

    evidence = await check_engine_set(cfg, cfg.engines, transport=engines.transport)

    assert evidence.problems == ()
    assert len(evidence.profiles) == 2
    assert evidence.calibration.status == "measured"


@pytest.mark.anyio
async def test_check_engine_set_reports_an_unreadable_store(cfg):
    cfg.profiles_path.write_text("{")

    evidence = await check_engine_set(cfg, cfg.engines)

    assert evidence.profiles is None
    assert evidence.calibration.status == "uncalibrated"
    assert evidence.problems[0].startswith(f"profile store {cfg.profiles_path} is unreadable")


@pytest.mark.anyio
async def test_check_engine_set_checks_only_live_engines_and_keeps_departed_rows(
    cfg, stored, engines
):
    stored("e0", "e1", "e2")
    engines["e1"].start = 2000.0

    evidence = await check_engine_set(cfg, cfg.engines, live={"e0"}, transport=engines.transport)

    assert evidence.problems == ()


@pytest.mark.anyio
async def test_check_engine_set_collects_every_gap(cfg, stored, engines):
    stored("e0")
    engines["e0"].start = 2000.0
    cfg.first_token_calibration_path = cfg.profiles_path.with_name("calibration.json")

    evidence = await check_engine_set(cfg, cfg.engines, transport=engines.transport)

    assert evidence.calibration.status == "rejected"
    assert "no profile for e1" in evidence.problems[0]
    assert evidence.problems[1].startswith("e0 profile generation differs")
    assert "first-token calibration" in evidence.problems[2]
