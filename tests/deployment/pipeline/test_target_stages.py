"""Tests for the stage arguments, fleet files and outcomes shared by the targets."""

from __future__ import annotations

import json

import pytest

from narwhal.config import EngineContract, FleetConfig
from narwhal.contracts import ATTESTATION, versioned
from narwhal.deployment.pipeline import target_stages
from narwhal.deployment.pipeline.deploy_graph import (
    CACHE_CAPTURE,
    MODEL_FETCH,
    ROUTER_PAIR,
    TRANSFER_MEASUREMENT,
)
from narwhal.deployment.pipeline.graph import INPUT, Fact, Rerun, Scope, Stage, StageGraph
from narwhal.deployment.pipeline.runner.contract import Input, Outcome, StaticTopology
from narwhal.deployment.pipeline.runner.runner import Runner
from narwhal.deployment.spec import router_settings
from narwhal.deployment.spec.inputs import Settings

SETTINGS = Settings(
    ttft_s=2.0,
    tpot_s=0.1,
    router_overhead_s=0.01,
    margin_s=0.5,
    prefill_lens="128,256",
    decode_input_lens="128",
    decode_concurrency="",
    warmup_requests=2,
    decode_repeats=None,
    input_tokens="128,256",
    samples=3,
    observation_timeout_s=30.0,
    router_url="http://r1:8000",
)

SPLIT_FLEET = {
    "schema": "narwhal.fleet",
    "schema_version": 2,
    "model": "m",
    "engines": [
        {"iid": "p0", "url": "http://127.0.0.1:1", "role": "prefill"},
        {"iid": "d0", "url": "http://127.0.0.1:2", "role": "decode"},
    ],
    "slo": {"ttft_s": 1.0, "tpot_s": 0.1},
    "profiles": {"path": "profiles.json"},
}

LIMITS = StageGraph(
    (Scope("W", "workstation", "Once per run", single=True),),
    (),
    (
        Stage("profile", "W", "Profiling", "p.md"),
        Stage("calibrate", "W", "Calibrating", "c.md", ("profile",)),
        Stage("fleet-limits", "W", "Limits", "l.md", ("calibrate",)),
    ),
    (Fact("sweep", INPUT, "W", "Sweep", "sweep", (Rerun("profile", onward=True),)),),
)


def write_json(path, value):
    """Write a value as JSON and create the parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def limits_runner(directory, calibrate, limits=None):
    """Runner of the profile, calibrate and fleet-limits stages."""

    def profile(context):
        write_json(context.directory / "host" / "profiles.json", {"profiles": []})

    actions = {"profile": profile, "calibrate": calibrate, "fleet-limits": limits or profile}
    topology = StaticTopology({})
    return Runner(
        LIMITS, directory, target="ssh", revision="r", actions=actions, topology=topology, probes={}
    )


SWEEP = {"sweep": Input.value(1, "flag")}
FLEET = {"engines": [{}, {}], "profiles": {"path": "profiles.json"}, "engine": {}}


@pytest.mark.parametrize(
    ("env", "capability", "capable"),
    [
        ({"NARWHAL_ENGINE_BACKEND": "vllm"}, CACHE_CAPTURE, True),
        ({"NARWHAL_ENGINE_BACKEND": "sglang"}, CACHE_CAPTURE, False),
        ({"NARWHAL_ENGINE_BACKEND": "sglang"}, TRANSFER_MEASUREMENT, True),
        ({"NARWHAL_ENGINE_BACKEND": "vllm"}, TRANSFER_MEASUREMENT, False),
        ({"NARWHAL_MODEL_SOURCE": "hf://org/model"}, MODEL_FETCH, True),
        ({}, MODEL_FETCH, False),
        ({}, ROUTER_PAIR, None),
    ],
)
def test_capable_says_which_capabilities_the_fleet_backend_has(env, capability, capable):
    assert target_stages.capable(env, capability) is capable


@pytest.mark.parametrize(
    ("backend", "concurrency", "repeats", "tail"),
    [
        ("vllm", "", None, ["--warmup-requests", "2"]),
        ("vllm", "", 2, ["--warmup-requests", "2", "--decode-repeats", "2"]),
        (
            "sglang",
            "4",
            None,
            ["--decode-concurrency", "4", "--decode-repeats", "1", "--no-router"],
        ),
        ("sglang", "", 3, ["--decode-repeats", "3", "--no-router"]),
    ],
)
def test_profile_args_follow_the_settings_and_backend(backend, concurrency, repeats, tail):
    values = Settings(
        **{**vars(SETTINGS), "decode_concurrency": concurrency, "decode_repeats": repeats}
    )

    args = target_stages.profile_args(values, "fleet.json", "limits.json", backend)

    assert args[:3] == ["narwhal-profile", "--fleet", "fleet.json"]
    assert args[-len(tail) :] == tail


@pytest.mark.parametrize(
    ("base", "tail"), [(None, ["out"]), ("attempt-1", ["--calibration-base", "attempt-1"])]
)
def test_calibrate_args_extend_an_earlier_calibration_when_given_one(base, tail):
    args = target_stages.calibrate_args(SETTINGS, "fleet.json", "out", base)

    assert "--observation-timeout-s" in args
    assert args[-len(tail) :] == tail


def test_profile_fleet_writes_profiles_under_the_work_directory(tmp_path):
    write_json(tmp_path / "fleet.json", FLEET)

    fleet = target_stages.profile_fleet(tmp_path / "fleet.json", "/work", {})

    assert fleet["profiles"]["path"] == "/work/profiles.json"


def test_profile_fleet_takes_the_fit_limits_and_the_margin_that_bounds_them(tmp_path):
    write_json(tmp_path / "fleet.json", SPLIT_FLEET)
    env = router_settings.env(
        {
            "profiles": {"maxDecodeFitMape": "0.08"},
            "controller": {"reactive": {"movementMargin": "0.08"}},
            "serving": {"maxConnections": 5},
        }
    )

    fleet = target_stages.profile_fleet(tmp_path / "fleet.json", "/work", env)
    write_json(tmp_path / "profiled.json", fleet)

    assert fleet["profiles"]["max_decode_fit_mape"] == 0.08
    assert "max_connections" not in fleet.get("serving", {})
    loaded = FleetConfig.load(tmp_path / "profiled.json")
    assert loaded.profile_validation.max_decode_fit_mape == 0.08


@pytest.mark.parametrize("on", [True, False])
def test_profile_fleet_takes_prefill_on_decode(tmp_path, on):
    write_json(tmp_path / "fleet.json", SPLIT_FLEET)
    env = router_settings.env({"serving": {"prefillOnDecode": on, "maxConnections": 5}})

    fleet = target_stages.profile_fleet(tmp_path / "fleet.json", "/work", env)
    write_json(tmp_path / "profiled.json", fleet)

    assert "max_connections" not in fleet.get("serving", {})
    assert FleetConfig.load(tmp_path / "profiled.json").serving.prefill_on_decode is on


def test_calibration_base_is_the_earlier_incomplete_attempt_of_the_same_fleet(tmp_path):
    bases = []
    fleet = tmp_path / "fleet.json"
    write_json(fleet, FLEET)

    def calibrate(context):
        bases.append(target_stages.calibration_base(context, SETTINGS, fleet))
        host = context.directory / "host"
        write_json(host / "fleet.json", FLEET)
        artifact = {"status": "incomplete", "input_tokens": [128, 256], "samples_per_group": 3}
        write_json(host / "first-token-calibration.json", artifact)
        if context.attempt == 1:
            raise RuntimeError("calibration incomplete")

    runner = limits_runner(tmp_path / "run", calibrate)
    with pytest.raises(RuntimeError):
        runner.run(SWEEP)
    runner.run(SWEEP)

    assert bases == [None, tmp_path / "run" / "stages" / "calibrate" / "attempt-1"]


def test_calibration_base_skips_an_attempt_of_another_fleet(tmp_path):
    bases = []
    fleet = tmp_path / "fleet.json"
    write_json(fleet, FLEET)

    def calibrate(context):
        bases.append(target_stages.calibration_base(context, SETTINGS, fleet))
        write_json(context.directory / "host" / "fleet.json", {"other": True})
        if context.attempt == 1:
            raise RuntimeError("calibration incomplete")

    runner = limits_runner(tmp_path / "run", calibrate)
    with pytest.raises(RuntimeError):
        runner.run(SWEEP)
    runner.run(SWEEP)

    assert bases == [None, None]


def calibrated(candidate, fleet=FLEET):
    """Calibrate action that writes a fleet file and a calibration with a candidate deadline."""

    def calibrate(context):
        host = context.directory / "host"
        write_json(host / "fleet.json", fleet)
        write_json(host / "first-token-calibration.json", {"candidate_deadline_s": candidate})

    return calibrate


def test_limits_fleet_sets_the_deadline_targets_and_router_paths(tmp_path):
    found = []

    def limits(context):
        env = {
            router_settings.ENV: json.dumps(
                {"serving": {"queue_capacity": 4, "queue_timeout_s": 1}}
            )
        }
        found.append(target_stages.limits_fleet(context, SETTINGS, env, "/work", "/state.json"))

    limits_runner(tmp_path / "run", calibrated(1.25), limits).run(SWEEP)
    fleet, candidate, targets = found[0]

    assert candidate == 1.25
    assert fleet["engine"]["first_token_timeout_s"] == 1.75
    assert fleet["engine"]["first_token_calibration_path"] == "/work/first-token-calibration.json"
    assert fleet["recovery"]["state_path"] == "/state.json"
    assert fleet["serving"]["queue_capacity"] == 4
    assert fleet["slo"]["ttft_s"] == targets.ttft_s == 2.0


@pytest.mark.parametrize(
    ("current", "lends"), [({}, None), ({"serving": {"prefillOnDecode": True}}, True)]
)
def test_limits_fleet_takes_profile_settings_only_from_the_current_spec(tmp_path, current, lends):
    write_json(tmp_path / "fleet.json", FLEET)
    earlier = {
        "serving": {"prefillOnDecode": True},
        "profiles": {"maxDecodeFitMape": "0.08"},
        "controller": {"reactive": {"movementMargin": "0.08"}},
    }
    profiled = target_stages.profile_fleet(
        tmp_path / "fleet.json", "/work", router_settings.env(earlier)
    )
    found = []

    def limits(context):
        env = router_settings.env(current)
        found.append(target_stages.limits_fleet(context, SETTINGS, env, "/work", "/state.json"))

    limits_runner(tmp_path / "run", calibrated(1.25, profiled), limits).run(SWEEP)
    fleet = found[0][0]

    assert fleet.get("serving", {}).get("prefill_on_decode") is lends
    assert "movement_margin" not in fleet.get("controller", {}).get("reactive", {})
    assert set(fleet["profiles"]) == {"path"}


def test_limits_fleet_refuses_role_minimums_above_the_number_of_engines(tmp_path):
    def limits(context):
        env = router_settings.env({"controller": {"minPrefill": 9}})
        target_stages.limits_fleet(context, SETTINGS, env, "/work", "/state.json")

    with pytest.raises(RuntimeError, match=r"spec\.controller\.minPrefill 9 permits zero"):
        limits_runner(tmp_path / "run", calibrated(1.25), limits).run(SWEEP)


def test_limits_fleet_refuses_a_calibration_without_a_candidate_deadline(tmp_path):
    def limits(context):
        target_stages.limits_fleet(context, SETTINGS, {}, "/work", "/state.json")

    with pytest.raises(RuntimeError, match="names no candidate deadline"):
        limits_runner(tmp_path / "run", calibrated(None), limits).run(SWEEP)


def attestation(path, launch):
    """Write an attestation document, with launch evidence when given."""
    fields = {**EngineContract().fields(), "engine_version": "1.0", "connector": "NixlConnector"}
    body = {"contract": fields, "sources": dict.fromkeys(fields, "test")}
    write_json(path, versioned(ATTESTATION, {**body, **({"launch": launch} if launch else {})}))
    return path


def test_attestation_outcome_returns_the_binding_and_contract(tmp_path):
    outcome = target_stages.attestation_outcome(attestation(tmp_path / "a.json", {"pid": 1}), "e1")

    assert isinstance(outcome, Outcome)
    assert set(outcome.products) == {"binding", "engine_contract"}
    assert outcome.products["binding"].startswith("sha256:")


def test_attestation_outcome_refuses_an_attestation_without_launch_evidence(tmp_path):
    with pytest.raises(ValueError, match="engine-1: the attestation holds no launch evidence"):
        target_stages.attestation_outcome(attestation(tmp_path / "a.json", None), "engine-1")


def test_restarted_engines_name_each_changed_engine_with_its_last_start(tmp_path):
    write_json(tmp_path / "router" / "lifecycle.json", {"process_starts": {"n1": 1234}})
    before = {"engines": {"engine-1": {"g": 1}, "engine-2": {"g": 1}, "engine-3": {"g": 1}}}
    state = {"engines": {"engine-1": {"g": 2}, "engine-2": {"g": 1}, "engine-3": {"g": 2}}}

    assert target_stages.restarted_engines(tmp_path, before, state) == (
        ["n1", "n3"],
        ["n1=1234", "n3"],
    )
