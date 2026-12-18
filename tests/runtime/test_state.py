"""Tests for the handoff document: snapshot, validation, signature, storage and restore."""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import hmac
import json

import pytest

from narwhal.runtime import state
from narwhal.runtime.lifecycle.builds import accept_build, promote_build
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
        pytest.param(("nonce",), "0F" * 16, "nonce", id="uppercase-nonce"),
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
        pytest.param(("builds",), {"current": None}, "handoff builds", id="builds"),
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


NONCE = "0f" * 16
OTHER_NONCE = "e1" * 16


def body_of(doc: dict) -> bytes:
    """Handoff body as the primary serves it."""
    return json.dumps(doc).encode()


def test_verified_returns_a_handoff_signed_over_the_request_nonce(router, token):
    doc = state.answer(router, NONCE)
    body = body_of(doc)

    assert (doc["schema_version"], doc["nonce"]) == (3, NONCE)
    assert state.verified(body, state.sign(doc, body, token), token, NONCE) == doc
    assert not state.earlier_release(doc)


@pytest.mark.parametrize(
    ("nonce", "version", "match"),
    [
        pytest.param(OTHER_NONCE, 3, "nonce of this request: a replay", id="other-nonce"),
        pytest.param(None, 3, "nonce of this request: a replay", id="no-nonce"),
        pytest.param(None, 2, "version 2 from a primary that signs over a nonce", id="downgrade"),
    ],
)
def test_verified_refuses_a_handoff_signed_over_another_request(
    router, token, nonce, version, match
):
    doc = state.answer(router, nonce)
    doc["schema_version"] = version
    body = body_of(doc)

    with pytest.raises(state.HandoffRefused, match=match):
        state.verified(body, state.sign(doc, body, token), token, NONCE)


def test_the_signature_covers_the_nonce(router, token):
    recorded = state.answer(router, OTHER_NONCE)
    signature = state.sign(recorded, body_of(recorded), token)
    forged = {**recorded, "nonce": NONCE}

    with pytest.raises(state.HandoffRefused, match="signature"):
        state.verified(body_of(forged), signature, token, NONCE)


def test_a_version_3_signature_covers_the_contract_epoch_holder_time_and_nonce(doc, token):
    doc = {**doc, "nonce": NONCE}
    body = body_of(doc)
    head = json.dumps(["handoff", doc["epoch"], doc["holder"], doc["at"], NONCE]).encode()
    digest = hmac.new(token.encode(), head + b"\n" + body, hashlib.sha256).hexdigest()

    assert doc["schema_version"] == 3
    assert state.sign(doc, body, token) == f"sha256={digest}"


def test_verified_accepts_version_2_of_an_earlier_release_without_a_nonce(
    doc, token, earlier_signature
):
    del doc["nonce"]
    doc["schema_version"] = 2
    body = body_of(doc)

    assert state.verified(body, earlier_signature(doc, body, token), token, NONCE) == doc
    assert state.earlier_release(doc)


def test_a_request_without_a_nonce_gets_version_2_signed_as_the_earlier_release_signs(
    router, token, earlier_signature
):
    doc = state.answer(router, None)
    body = body_of(doc)

    assert (doc["schema_version"], doc["nonce"]) == (2, None)
    assert state.sign(doc, body, token) == earlier_signature(doc, body, token)


def test_verified_compares_the_nonce_in_constant_time(router, token, monkeypatch):
    compared = []
    compare = state.hmac.compare_digest

    def spy(given, expected):
        compared.append((given, expected))
        return compare(given, expected)

    monkeypatch.setattr(state.hmac, "compare_digest", spy)
    doc = state.answer(router, OTHER_NONCE)
    body = body_of(doc)

    with pytest.raises(state.HandoffRefused, match="replay"):
        state.verified(body, state.sign(doc, body, token), token, NONCE)

    assert (OTHER_NONCE.encode(), NONCE.encode()) in compared


def test_each_nonce_comes_from_secrets_and_is_new(monkeypatch):
    drawn = [state.new_nonce() for _ in range(2)]
    sizes = []
    monkeypatch.setattr(state.secrets, "token_hex", lambda size: sizes.append(size) or NONCE)

    assert state.new_nonce() == NONCE
    assert sizes == [16]
    assert drawn[0] != drawn[1]
    assert all(state.NONCE.fullmatch(nonce) for nonce in drawn)


@pytest.mark.parametrize(
    ("body", "signer", "match"),
    [
        pytest.param(None, "cd" * 32, "signature", id="other-token"),
        pytest.param(b"{", None, "not JSON", id="torn"),
        pytest.param(b"[]", None, "not an object", id="list"),
    ],
)
def test_verified_refuses_a_handoff_the_token_did_not_sign(router, token, body, signer, match):
    doc = state.answer(router, NONCE)
    body = body or body_of(doc)
    signature = state.sign(doc, body, signer or token)

    with pytest.raises(state.HandoffRefused, match=match):
        state.verified(body, signature, token, NONCE)


@pytest.mark.parametrize(("version", "release"), [(1, "an earlier"), (4, "a later")])
def test_verified_names_the_release_of_an_unreadable_handoff_version(
    router, token, version, release
):
    doc = state.answer(router, NONCE)
    doc["schema_version"] = version
    body = body_of(doc)

    with pytest.raises(state.HandoffIncompatible, match=release):
        state.verified(body, state.sign(doc, body, token), token, NONCE)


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


@pytest.fixture
def upgrading(make_router, contract, upgrade, two_builds):
    """Router with a next build that d1 runs, and process identities for its engines."""
    router = make_router(engine_contract=contract)
    two_builds(router, ["d1"], upgrade)
    router.lifecycle.process_starts.update(dict.fromkeys(router.membership.ids, 1.0))
    return router


def test_apply_restores_accepted_builds(upgrading, make_router, contract):
    replacement = make_router(engine_contract=contract)

    report = state.apply(replacement, json.loads(json.dumps(state.snapshot(upgrading))))

    assert report.applied
    assert replacement.builds == upgrading.builds
    assert replacement.scheduler.builds == {"p0": "current", "d0": "current", "d1": "next"}


@pytest.mark.parametrize(
    ("name", "value"),
    [("standby_peer", "http://peer:8000"), ("lease", object())],
    ids=["standby-peer", "lease"],
)
def test_apply_drops_next_build_on_router_pair(
    upgrading, make_router, contract, caplog, name, value
):
    replacement = make_router(engine_contract=contract)
    setattr(replacement, name, value)

    assert state.apply(replacement, state.snapshot(upgrading)).applied

    assert (replacement.builds.current, replacement.builds.next) == (contract, None)
    assert (replacement.builds.bound, replacement.builds.on_next) == ((), set())
    assert replacement.scheduler.builds is None
    assert "handoff next engine build dropped" in caplog.text


def test_apply_keeps_promoted_build(upgrading, make_router, contract, bind_members):
    bind_members(upgrading)
    promote_build(upgrading)
    replacement = make_router(engine_contract=contract)

    assert state.apply(replacement, state.snapshot(upgrading)).applied

    assert replacement.cfg.engine_contract == upgrading.cfg.engine_contract
    assert replacement.scheduler.builds is None


def test_apply_keeps_next_build_after_fleet_file_edit(
    upgrading, make_router, upgrade, bind_members
):
    bind_members(upgrading)
    promote_build(upgrading)
    second = dataclasses.replace(upgrade, engine_version="0.3")
    accept_build(upgrading, second, ["d1"])
    upgrading.builds.record("d1", second)
    edited = make_router(engine_contract=upgrade)

    assert state.apply(edited, state.snapshot(upgrading)).applied

    assert (edited.builds.current, edited.builds.next) == (upgrade, second)
    assert edited.builds.origin == upgrade.fingerprint()
    assert edited.scheduler.builds == {"p0": "current", "d0": "current", "d1": "next"}


@pytest.mark.parametrize("build", ["current", "next"])
def test_apply_drops_builds_with_another_cache_geometry(upgrading, make_router, contract, build):
    doc = copy.deepcopy(state.snapshot(upgrading))
    doc["builds"][build]["kv_heads"] = 4
    replacement = make_router(engine_contract=contract)

    assert state.apply(replacement, doc).applied

    assert (replacement.builds.current, replacement.builds.next) == (contract, None)
    assert replacement.scheduler.builds is None


def test_apply_keeps_changed_fleet_file_contract(upgrading, make_router, contract):
    changed = dataclasses.replace(contract, engine_version="0.3")
    replacement = make_router(engine_contract=changed)

    assert state.apply(replacement, state.snapshot(upgrading)).applied

    assert replacement.cfg.engine_contract == changed
    assert replacement.builds.next is None
