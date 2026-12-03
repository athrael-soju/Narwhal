"""Test the `profile`, profile generation and `slo` preflight gates."""

from __future__ import annotations

import json

import pytest

from narwhal.diagnostics.check.profiles import gate_profile, gate_profile_generation, gate_slo
from narwhal.diagnostics.check.report import Report
from narwhal.engines.attestation import EngineIdentity
from narwhal.profiling.calibration import CalibrationCheck
from narwhal.profiling.generation import identity_generation
from narwhal.profiling.model import profile_row
from narwhal.profiling.store import ProfileStore

# Generation digest of an engine at version 1.0.0, started at 100.
LIVE = identity_generation(EngineIdentity("1.0.0", 100.0)).digest


@pytest.mark.parametrize(
    ("p0", "contracted", "problem"),
    [
        pytest.param({}, False, None, id="measured"),
        pytest.param({"nominal": True}, False, None, id="nominal"),
        pytest.param({"nominal": True}, True, "p0 has a nominal profile", id="nominal-contract"),
        pytest.param({"decode_fit_mape": 0.5}, False, "p0 decode_fit_mape", id="fit-error"),
    ],
)
def test_the_profile_gate_checks_each_profile_against_the_validation_limits(
    load_fleet, fleet, contract, save_profiles, profile, p0, contracted, problem
):
    cfg = load_fleet(fleet, {"engine_contract": contract} if contracted else {})
    save_profiles(cfg, profile("p0", **p0), profile("d0"))
    rep = Report()

    gate_profile(cfg, rep)

    assert [problem in line for line in rep.failed] == ([] if problem is None else [True])


@pytest.mark.parametrize(
    ("iids", "problem"),
    [
        pytest.param(["p0"], "d0 has no profile", id="missing"),
        pytest.param(["p0", "d0", "x0"], "x0 has a profile but no configured engine", id="stale"),
    ],
)
def test_the_profile_gate_matches_the_store_to_the_configured_engines(
    load_fleet, fleet, save_profiles, profile, iids, problem
):
    cfg = load_fleet(fleet)
    save_profiles(cfg, *map(profile, iids))
    rep = Report()

    gate_profile(cfg, rep)

    assert [problem in line for line in rep.failed] == [True]


@pytest.mark.parametrize(
    ("recorded", "remedy"),
    [
        pytest.param({}, "re-run narwhal-profile with --limits", id="plain"),
        pytest.param({"decode_skipped": True}, "pass shorter --decode-input-lens", id="kv-bound"),
    ],
)
def test_the_profile_gate_warns_when_decode_stops_below_the_recorded_sequence_limit(
    load_fleet, fleet, save_profiles, profile, recorded, remedy
):
    cfg = load_fleet(fleet)
    save_profiles(cfg, profile("p0"), profile("d0"))
    evidence = {"profile": profile_row(profile("p0")), "max_num_seqs": 16} | recorded
    samples = cfg.profiles_path.with_suffix(".samples.json")
    samples.write_text(json.dumps({"engines": {"p0": evidence}}))
    rep = Report()

    gate_profile(cfg, rep)

    assert rep.failed == []
    assert len(rep.warnings) == 1
    assert "p0 profile measures decode up to 8 requests" in rep.warnings[0]
    assert remedy in rep.warnings[0]


@pytest.mark.parametrize(
    ("digest", "version", "problem"),
    [
        pytest.param(LIVE, 200, None, id="same"),
        pytest.param(None, 200, "no generation evidence", id="unbound"),
        pytest.param("sha256:" + "0" * 64, 200, "differs from the live engine", id="differs"),
        pytest.param(LIVE, 500, "profile generation unreadable", id="unreadable"),
    ],
)
@pytest.mark.anyio
async def test_the_generation_gate_compares_each_profile_with_its_live_engine(
    load_fleet, fleet, save_profiles, profile, transport, engine_routes, digest, version, problem
):
    cfg = load_fleet(fleet)
    store = save_profiles(cfg, profile("p0", generation_digest=digest), profile("d0"))
    routes = engine_routes("p0") | ({} if version == 200 else {"p0/version": version})
    rep = Report()

    unsafe = await gate_profile_generation(cfg, store, {"p0"}, rep, transport(routes))

    assert unsafe == (set() if problem is None else {"p0"})
    assert [problem in line for line in rep.failed] == ([] if problem is None else [True])


@pytest.mark.parametrize(
    ("fields", "outcome"),
    [
        pytest.param({}, None, id="holds"),
        pytest.param({"tpot_intercept": 0.2}, "p0 tpot", id="tpot"),
        pytest.param(
            {"ttft_c": 3.0}, "p0 ttft target is below its own single-token prefill time", id="ttft"
        ),
    ],
)
def test_the_slo_gate_checks_each_profile_against_the_targets(
    load_fleet, fleet, save_profiles, profile, fields, outcome
):
    cfg = load_fleet(fleet)
    store = save_profiles(cfg, profile("p0", **fields))
    rep = Report()

    gate_slo(cfg, store, rep)

    assert rep.skipped == ["d0 slo: no profile"]
    assert [outcome in failure for failure in rep.failed] == ([] if outcome is None else [True])


@pytest.mark.parametrize(
    ("deadline", "status", "failed"),
    [
        pytest.param(1.0, "measured", False, id="fits"),
        pytest.param(2.5, "reused", True, id="exceeds"),
        pytest.param(2.5, "uncalibrated", False, id="uncalibrated"),
    ],
)
def test_the_slo_gate_adds_the_first_token_budget_to_the_slowest_prefill(
    load_fleet, fleet, save_profiles, profile, deadline, status, failed
):
    cfg = load_fleet(fleet, {"engine.first_token_timeout_s": deadline})
    store = save_profiles(cfg, profile("p0"), profile("d0", ttft_b=2e-4))
    calibration = CalibrationCheck(status, longest_input_tokens=1000)
    rep = Report()

    gate_slo(cfg, store, rep, calibration)

    assert ["d0 prefill of 1000 tokens" in failure for failure in rep.failed] == [True] * failed


def test_the_slo_gate_skips_the_budget_without_profiles(load_fleet, fleet):
    cfg = load_fleet(fleet)
    rep = Report()

    gate_slo(
        cfg,
        ProfileStore(cfg.profiles_path),
        rep,
        CalibrationCheck("measured", longest_input_tokens=10),
    )

    assert rep.failed == []
