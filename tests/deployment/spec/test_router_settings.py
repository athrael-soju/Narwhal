"""Tests for the router settings of a fleet spec and their checks."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment.spec import router_settings
from narwhal.deployment.spec.inputs import digested_by
from narwhal.deployment.spec.router_settings import ENV
from narwhal.serving.policy import ServingPolicy


def test_sections_gives_the_fleet_file_keys_and_values_of_the_spec_settings():
    spec = {
        "controller": {"minPrefill": 2, "thresholds": {"cooldownS": "5.5"}},
        "serving": {"admission": "open", "preFillOnDecode": True},
        "recovery": {"health": "not a section"},
        "slo": {"ttftS": "1"},
    }

    assert router_settings.sections(spec) == {
        "controller": {"min_prefill": 2, "thresholds": {"cooldown_s": 5.5}},
        "serving": {"admission": "open"},
    }


def test_env_carries_the_sections_in_one_variable_that_read_returns():
    env = router_settings.env({"recovery": {"resume": True, "ejectAfter": 4}})

    assert router_settings.read(env) == {"recovery": {"resume": True, "eject_after": 4}}
    assert router_settings.env({"slo": {}}) == {}
    assert router_settings.read({}) == {}


def test_env_carries_the_fit_limits_in_their_own_variable():
    env = router_settings.env(
        {"profiles": {"maxDecodeFitMape": "0.08"}, "serving": {"maxConnections": 5}}
    )

    assert json.loads(env[router_settings.PROFILE_ENV]) == {"max_decode_fit_mape": 0.08}
    assert "profiles" not in json.loads(env[ENV])
    assert router_settings.read(env) == {
        "serving": {"max_connections": 5},
        "profiles": {"max_decode_fit_mape": 0.08},
    }


def test_env_sets_prefill_on_decode_profiling_var():
    on = router_settings.env({"serving": {"prefillOnDecode": True}})
    off = router_settings.env({"serving": {"prefillOnDecode": False}})

    assert on["NARWHAL_PROFILE_PREFILL_ON_DECODE"] == "true"
    assert json.loads(on[ENV]) == {"serving": {"prefill_on_decode": True}}
    assert "NARWHAL_PROFILE_PREFILL_ON_DECODE" not in off


def test_media_domains_reach_router_and_launch():
    env = router_settings.env({"serving": {"mediaDomains": ["a.example"]}})

    assert router_settings.read(env) == {"serving": {"media_domains": ["a.example"]}}
    assert json.loads(env[router_settings.MEDIA_ENV]) == ["a.example"]
    assert digested_by(router_settings.MEDIA_ENV) == ("discovery",)
    assert router_settings.problems(env) == []


def test_media_pixel_limits_reach_router_settings():
    env = router_settings.env({"serving": {"mediaMinPixels": 65536, "mediaMaxPixels": 16777216}})

    assert router_settings.read(env) == {
        "serving": {"media_min_pixels": 65536, "media_max_pixels": 16777216}
    }
    assert router_settings.MEDIA_ENV not in env
    assert digested_by(ENV) == ("slo",)
    assert router_settings.problems(env) == []


def test_media_max_pixels_below_min_rejected():
    env = router_settings.env({"serving": {"mediaMinPixels": 100, "mediaMaxPixels": 99}})

    assert router_settings.problems(env) == [
        "spec.serving.mediaMaxPixels 99 is below spec.serving.mediaMinPixels 100"
    ]


@pytest.mark.parametrize("backend", ["sglang", "trtllm"])
def test_media_domains_require_vllm(backend):
    env = router_settings.env({"serving": {"mediaDomains": ["a.example"]}})

    [problem] = router_settings.problems({**env, "NARWHAL_ENGINE_BACKEND": backend})

    assert problem.startswith("spec.serving.mediaDomains must be empty")


def test_read_refuses_a_variable_with_a_section_the_router_lacks():
    with pytest.raises(ValueError, match=ENV):
        router_settings.read({ENV: json.dumps({"other": {}})})


def test_merge_writes_the_settings_over_the_fleet_file_sections():
    fleet = {"serving": {"admission": "open", "max_connections": 8}}

    router_settings.merge(fleet, {"serving": {"max_connections": 16}, "recovery": {"resume": True}})

    assert fleet == {
        "serving": {"admission": "open", "max_connections": 16},
        "recovery": {"resume": True},
    }


def test_problems_names_each_spec_field_the_router_refuses():
    env = router_settings.env(
        {"serving": {"maxConnections": 0}, "controller": {"reactive": {"windowS": "0"}}}
    )

    problems = router_settings.problems(env)

    assert problems[0].startswith("spec.serving.maxConnections must be at least 1")
    assert problems[1].startswith("spec.controller.reactive.windowS must be positive")


def test_problems_names_a_fit_limit_above_the_movement_margin_in_spec_terms():
    env = router_settings.env({"profiles": {"maxDecodeFitMape": "0.08"}})

    assert router_settings.problems(env) == [
        "spec.profiles.maxDecodeFitMape 0.08 exceeds spec.controller.reactive.movementMargin 0.05"
    ]


@pytest.mark.parametrize(
    "spec",
    [
        {},
        {"serving": {"maxConnections": 5}},
        {
            "profiles": {"maxDecodeFitMape": "0.08"},
            "controller": {"reactive": {"movementMargin": "0.08"}},
        },
        {"recovery": {"engineRestartPolicy": "whole_wave"}},
    ],
    ids=["none", "valid", "fit-limit-within-margin", "whole-wave-needs-a-contract-the-run-writes"],
)
def test_problems_accepts_settings_the_router_accepts(spec):
    assert router_settings.problems(router_settings.env(spec)) == []


HOSTS = {f"NARWHAL_NODE_{n}_SSH": f"node-{n}" for n in range(1, 5)}


@pytest.mark.parametrize(
    ("hosts", "floors", "problem"),
    [
        pytest.param(HOSTS, (2, 2), "", id="large-enough"),
        pytest.param(HOSTS, (2, 3), "exceeds the fleet size 4", id="too-small"),
        pytest.param({}, (2, 2), "", id="unknown-size"),
        pytest.param({}, (2**31 - 1, 1), "in a fleet of 64", id="above-the-maximum"),
    ],
)
def test_problems_compares_the_role_minimums_with_the_number_of_engines(hosts, floors, problem):
    prefill, decode = floors
    env = router_settings.env({"controller": {"minPrefill": prefill, "minDecode": decode}})

    assert problem in "; ".join(router_settings.problems(env | hosts))
    assert bool(router_settings.problems(env | hosts)) is bool(problem)


def test_opening_prefill_reaches_the_fleet_file():
    env = router_settings.env({"controller": {"openingPrefill": 4}})

    assert router_settings.read(env) == {"controller": {"opening_prefill": 4}}
    assert router_settings.problems(env) == []


def test_problems_refuses_negative_opening_prefill():
    env = router_settings.env({"controller": {"openingPrefill": -1}})

    assert router_settings.problems(env) == [
        "spec.controller.openingPrefill must be nonnegative, got -1"
    ]


def test_problems_reports_a_malformed_variable():
    assert router_settings.problems({ENV: json.dumps({"other": {}})})[0].startswith(ENV)


@pytest.mark.parametrize(
    ("fleet", "args", "seconds"),
    [
        ({}, [], 30.0),
        ({"serving": {"graceful_timeout_s": 5}}, ["--shutdown-drain", "2"], 7.0),
        ({"serving": {"graceful_timeout_s": 5}}, ["--graceful-timeout=3"], 3.0),
    ],
)
def test_drain_seconds_adds_the_shutdown_drain_to_the_graceful_timeout(fleet, args, seconds):
    assert router_settings.drain_seconds(fleet, args) == seconds


def test_drain_seconds_refuses_an_option_that_is_no_number():
    with pytest.raises(ValueError, match="graceful timeout or shutdown drain"):
        router_settings.drain_seconds({}, ["--shutdown-drain", "soon"])


def test_lease_safety_margin_takes_the_last_option_or_the_default():
    assert router_settings.lease_safety_margin(["--lease-safety-margin", "2", "--x"]) == 2.0
    assert router_settings.lease_safety_margin() == 1.0
    with pytest.raises(ValueError, match="'soon' is no number"):
        router_settings.lease_safety_margin(["--lease-safety-margin=soon"])


def test_schema_describes_each_setting_of_a_section_by_its_camel_case_field():
    schema = router_settings.schema("serving", "Serving")

    assert schema["properties"]["maxConnections"]["type"] == "integer"
    assert schema["properties"]["admission"]["enum"] == ["predictive", "open"]
    assert schema["properties"]["prefillOnDecode"]["type"] == "boolean"
    assert schema["properties"]["requestTimeoutS"]["type"] == "string"


def test_schema_journal_minimum_is_the_smallest_limit_the_router_accepts():
    schema = router_settings.schema("serving", "Serving")
    minimum = schema["properties"]["maxJournalBytes"]["minimum"]

    ServingPolicy(max_journal_bytes=minimum).validate()
    with pytest.raises(ValueError, match="max_journal_bytes"):
        ServingPolicy(max_journal_bytes=minimum - 1).validate()
