"""Tests for the NarwhalFleet CRD, its schema defaults and its digest."""

from __future__ import annotations

import copy

import pytest

from narwhal.deployment.spec.fleet_resource import crd, identity, rules


def test_crd_carries_the_digest_of_its_own_spec():
    found = crd.crd()

    assert found["metadata"]["name"] == identity.CRD_NAME
    assert found["metadata"]["annotations"][identity.SCHEMA_SHA256] == crd.schema_digest()
    assert found["spec"]["names"]["kind"] == identity.KIND
    assert crd.crd_current(found)


def test_crd_current_ignores_the_fields_the_api_server_adds():
    stored = copy.deepcopy(crd.crd())
    stored["spec"]["conversion"] = {"strategy": "None"}
    stored["metadata"]["resourceVersion"] = "7"

    assert crd.crd_current(stored)


@pytest.mark.parametrize(
    ("dotted", "value"),
    [("metadata.name", "other.example.com"), ("spec.scope", "Cluster")],
)
def test_crd_current_refuses_a_crd_of_another_name_or_schema(dotted, value):
    stored = copy.deepcopy(crd.crd())
    section, key = dotted.split(".")
    stored[section][key] = value

    assert not crd.crd_current(stored)


def test_with_defaults_fills_the_defaults_the_api_server_fills():
    fleet = {"spec": {"engines": {"model": {"name": "m"}}, "slo": {"ttftS": "1", "tpotS": "0.1"}}}

    spec = crd.with_defaults(fleet)["spec"]

    assert spec["slo"] == {"ttftS": "1", "tpotS": "0.1", "routerOverheadS": "0.05"}
    assert spec["profiling"]["warmupRequests"] == 2
    assert spec["fabric"]["workload"]["headroom"] == "1.25"
    assert (spec["stopped"], spec["retainRuns"]) == (False, 3)
    assert fleet["spec"]["slo"] == {"ttftS": "1", "tpotS": "0.1"}


def test_with_defaults_fills_each_item_of_a_list():
    fleet = {"spec": {"ssh": {"hosts": [{"name": "a"}, {"name": "b", "engines": False}]}}}

    hosts = crd.with_defaults(fleet)["spec"]["ssh"]["hosts"]

    assert [host["engines"] for host in hosts] == [True, False]


def test_canonical_writes_compact_json_with_sorted_keys():
    assert crd.canonical({"b": 1, "a": [1, 2]}) == b'{"a":[1,2],"b":1}'


def test_stage_condition_names_the_condition_of_a_kubernetes_stage():
    assert identity.stage_condition("discover") == f"stage.{identity.qualified('discover')}"
    with pytest.raises(ValueError, match="frobnicate is not a stage"):
        identity.stage_condition("frobnicate")


def test_cel_match_refuses_a_pattern_with_a_single_quote():
    assert rules.cel_match("^a$") == "self.matches(r'^a$')"
    with pytest.raises(ValueError, match="single quote"):
        rules.cel_match("it's")
