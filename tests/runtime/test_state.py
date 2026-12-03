"""Tests for the handoff document: snapshot, validation, signature, storage and restore."""

from __future__ import annotations

import copy
import json

import pytest

from narwhal.runtime import state
from narwhal.types import Role


@pytest.fixture
def doc(router) -> dict:
    """Handoff of a router with counters, an ejected engine and a changed role."""
    router.served, router.failed = 7, 2
    router.lease_epoch, router.lease_holder = 3, "router-a:1"
    router.scheduler.eject("d1", "liveness")
    router.monitor.instances["d0"].role = Role.PREFILL
    return state.snapshot(router)


def test_a_saved_handoff_loads_back_unchanged(doc, tmp_path):
    path = tmp_path / "nested" / "handoff.json"

    state.write(path, doc)

    assert state.load(path) == doc
    assert [p.name for p in path.parent.iterdir()] == ["handoff.json"]


def test_apply_restores_roles_ejections_and_counters_on_a_new_router(doc, replacement):
    report = state.apply(replacement, doc)

    assert (report.applied, report.epoch, report.holder) == (True, 3, "router-a:1")
    assert (report.roles_applied, report.ejected, report.served, report.failed) == (3, ["d1"], 7, 2)
    assert replacement.monitor.instances["d0"].role is Role.PREFILL
    assert set(replacement.scheduler.ejected) == {"d1"}
    assert (replacement.served, replacement.failed) == (7, 2)
    assert replacement.outcome_reasons["failed"] == {"unclassified": 2}


def test_apply_without_a_handoff_reports_it():
    report = state.apply(None, None)

    assert (report.applied, report.why) == (False, "no handoff file")


def test_apply_refuses_a_handoff_of_another_engine_set(doc, replacement):
    doc = {**doc, "engines": ["d0", "p0"], "membership": None}

    report = state.apply(replacement, doc)

    assert not report.applied
    assert "['d0', 'p0']" in report.why


def test_apply_refuses_a_handoff_of_another_restart_policy(doc, wave_router):
    report = state.apply(wave_router, doc)

    assert not report.applied
    assert "restart policy" in report.why


def later_membership(doc: dict, engines: list[dict]) -> dict:
    """Copy of a handoff that carries a generation 2 membership of the given engines."""
    doc = copy.deepcopy(doc)
    doc["membership"] = {"generation": 2, "engines": engines}
    doc["engines"] = sorted(row["iid"] for row in engines)
    doc["roles"] = {}
    doc["ejected"] = []
    return doc


def test_apply_adopts_a_later_membership_whose_engines_have_profiles(
    doc, replacement, write_profiles
):
    rows = [*doc["membership"]["engines"], {"iid": "d2", "url": "http://d2:8000", "role": "decode"}]
    write_profiles(["p0", "d0", "d1", "d2"])

    report = state.apply(replacement, later_membership(doc, rows))

    assert report.membership_adopted
    assert (replacement.membership.generation, sorted(replacement.membership.ids)) == (
        2,
        ["d0", "d1", "d2", "p0"],
    )


def test_apply_refuses_a_later_membership_without_profiles(doc, replacement):
    rows = [*doc["membership"]["engines"], {"iid": "d2", "url": "http://d2:8000", "role": "decode"}]

    report = state.apply(replacement, later_membership(doc, rows))

    assert not report.applied
    assert "d2" in report.why


def test_apply_refuses_a_membership_that_differs_from_its_engine_list(doc, replacement):
    changed = later_membership(doc, doc["membership"]["engines"])
    changed["engines"] = ["d0", "p0"]

    report = state.apply(replacement, changed)

    assert "differs from its engine list" in report.why


@pytest.mark.parametrize(
    ("path", "value", "match"),
    [
        pytest.param(("epoch",), -1, "epoch", id="negative-epoch"),
        pytest.param(("holder",), 7, "holder", id="numeric-holder"),
        pytest.param(("lifecycle",), None, "lifecycle state", id="no-lifecycle"),
        pytest.param(("lifecycle", "records"), {}, "records", id="records-object"),
        pytest.param(("lifecycle", "records"), [{"state": "x"}], "name engines", id="unnamed"),
        pytest.param(("lifecycle", "wave_id"), 1, "wave_id", id="numeric-wave"),
        pytest.param(("lifecycle", "engine_restart_policy"), "x", "policy", id="policy"),
        pytest.param(("lifecycle", "process_starts"), {"zz": 1.0}, "process_starts", id="starts"),
        pytest.param(("inference_sources",), {"d0": ["zz"]}, "inference_sources", id="sources"),
        pytest.param(("demand_risk",), [], "demand_risk", id="risk-list"),
        pytest.param(("demand_risk",), {"events": {}}, "kind", id="risk-kind"),
        pytest.param(("demand_risk",), {"kind": "k", "age_s": -1, "events": {}}, "age_s", id="age"),
        pytest.param(("demand_risk",), {"kind": "k", "events": {"e": -1}}, "events", id="events"),
        pytest.param(("membership", "generation"), -1, "generation", id="generation"),
        pytest.param(("membership",), {"generation": 1}, "membership", id="membership-engines"),
    ],
)
def test_validate_names_the_field_a_handoff_breaks(doc, path, value, match):
    target = doc
    for name in path[:-1]:
        target = target[name]
    target[path[-1]] = value

    with pytest.raises(ValueError, match=match):
        state.validate(doc)


def test_validate_refuses_a_membership_that_names_an_engine_twice(doc):
    doc["membership"]["engines"].append(doc["membership"]["engines"][0])

    with pytest.raises(ValueError, match="twice"):
        state.validate(doc)


def test_write_refuses_an_invalid_handoff_and_writes_nothing(doc, tmp_path):
    doc["epoch"] = -1

    with pytest.raises(ValueError, match="epoch"):
        state.write(tmp_path / "handoff.json", doc)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("content", [None, "{"], ids=["missing", "torn"])
def test_load_returns_none_for_a_missing_or_torn_file(tmp_path, content):
    path = tmp_path / "handoff.json"
    if content is not None:
        path.write_text(content)

    assert state.load(path) is None


def test_verified_returns_a_handoff_the_control_token_signed(doc, token):
    body = json.dumps(doc).encode()

    assert state.verified(body, state.sign(doc, body, token), token) == doc


@pytest.mark.parametrize(
    ("body", "signer", "match"),
    [
        pytest.param(None, "cd" * 32, "signature", id="other-token"),
        pytest.param(b"{", None, "not JSON", id="torn"),
        pytest.param(b"[]", None, "not an object", id="list"),
    ],
)
def test_verified_refuses_a_handoff_the_token_did_not_sign(doc, token, body, signer, match):
    body = body or json.dumps(doc).encode()
    signature = state.sign(doc, body, signer or token)

    with pytest.raises(state.HandoffRefused, match=match):
        state.verified(body, signature, token)


@pytest.mark.parametrize(("version", "release"), [(1, "an earlier"), (3, "a later")])
def test_verified_names_the_release_of_an_unreadable_handoff_version(doc, token, version, release):
    doc["schema_version"] = version
    body = json.dumps(doc).encode()

    with pytest.raises(state.HandoffIncompatible, match=release):
        state.verified(body, state.sign(doc, body, token), token)


def test_sign_refuses_an_empty_token(doc):
    with pytest.raises(state.HandoffRefused, match="token"):
        state.sign(doc, b"{}", "")


def test_handoff_writer_keeps_the_later_handoff(doc, tmp_path):
    writer = state.HandoffWriter(tmp_path / "handoff.json")
    first, second = writer.take(), writer.take()
    later = {**doc, "epoch": 9}

    writer.write(second, later)
    writer.write(first, doc)

    assert state.load(writer.path)["epoch"] == 9


@pytest.mark.anyio
async def test_publish_writes_the_router_snapshot_to_its_state_path(router):
    router.served = 4

    await state.publish(router)

    assert state.load(router.cfg.state_path)["counters"]["served"] == 4


def test_persist_survives_an_unwritable_state_path(make_router, tmp_path):
    (tmp_path / "blocked").touch()
    router = make_router(state_path=tmp_path / "blocked" / "handoff.json")

    state.persist(router)

    assert (tmp_path / "blocked").is_file()
