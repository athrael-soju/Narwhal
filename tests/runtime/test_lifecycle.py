"""Tests for engine drains, restart waves, readmission, joins and leaves."""

from __future__ import annotations

import dataclasses
import time

import pytest

from narwhal.config import EngineSpec
from narwhal.runtime.lifecycle.join import join_refusal, spec_problem
from narwhal.runtime.lifecycle.leave import complete_leaves, leave_refusal
from narwhal.runtime.lifecycle.manager import RECOVERY_RETRY_S
from narwhal.runtime.lifecycle.records import LifecycleError, ValidationOutcome
from narwhal.serving.router.membership import Membership
from narwhal.types import Request

ALL = ["p0", "d0", "d1"]


def actions(router) -> list[str]:
    """Actions of the lifecycle events recorded by a router."""
    return [event["action"] for event in router.lifecycle.events]


def passed(engines, start=2000.0) -> ValidationOutcome:
    """Validation outcome in which every engine passed, with one process start."""
    outcome = ValidationOutcome()
    for iid in engines:
        outcome.starts[iid] = start
        outcome.ok(iid, "health")
    return outcome


@pytest.mark.parametrize(
    ("engines", "options", "match"),
    [
        pytest.param(["zz"], {}, "unknown engine", id="unknown"),
        pytest.param(["d0"], {"deadline_s": 0.0}, "deadline_s", id="zero-deadline"),
        pytest.param(["d0", "d1"], {}, "exactly one engine", id="two-engines"),
        pytest.param(["d0"], {"wave": True}, "every configured engine", id="partial-wave"),
        pytest.param(
            ALL, {"wave": True, "restart": False}, "restart must be true", id="wave-no-restart"
        ),
    ],
)
def test_begin_refuses_a_drain_the_fleet_contract_forbids(router, engines, options, match):
    settings = {"wave": False, "deadline_s": 30.0, **options}

    with pytest.raises(LifecycleError, match=match):
        router.lifecycle.begin(engines, **settings)


def test_begin_refuses_a_single_drain_under_the_whole_wave_policy(wave_router):
    router = wave_router

    with pytest.raises(LifecycleError, match="whole-wave"):
        router.lifecycle.begin(["d0"], wave=False, deadline_s=30.0)


def test_a_drained_engine_with_a_recorded_identity_is_ready_to_stop(router):
    manager = router.lifecycle

    assert manager.begin(["d0"], wave=False, deadline_s=30.0)
    assert manager.records["d0"].state == "draining"
    manager.record_old_identity("d0", 1500.0)

    view = manager.view()["engines"]["d0"]
    assert (view["state"], view["ready_to_stop"], view["accepts_new"]) == ("drained", True, False)
    assert actions(router) == ["drain_started", "process_recorded", "drain_complete"]
    assert manager.held_out() == {"d0": "drained"}


def test_a_drained_engine_outside_a_wave_leaves_the_wave_not_ready_to_stop(router):
    manager = router.lifecycle
    manager.begin(["d0"], wave=False, deadline_s=30.0)
    manager.record_old_identity("d0", 1500.0)

    assert manager.view()["wave"] == {"id": "", "active": False, "ready_to_stop": False}


def test_a_drain_without_a_process_identity_is_blocked_until_one_is_recorded(router):
    manager = router.lifecycle
    manager.begin(["d0"], wave=False, deadline_s=30.0)

    manager.record_old_identity("d0", None, "sidecar silent")

    assert (manager.records["d0"].state, manager.records["d0"].error) == (
        "blocked",
        "sidecar silent",
    )
    manager.record_old_identity("d0", 1500.0)
    assert manager.records["d0"].state == "drained"


def test_a_drain_past_its_deadline_reports_the_resident_requests(router, monkeypatch):
    manager = router.lifecycle
    manager.begin(["d0"], wave=False, deadline_s=30.0)
    router.monitor.instances["d0"].decode["r1"] = Request("r1", 10)
    monkeypatch.setattr(time, "time", lambda: manager.records["d0"].deadline_at + 1.0)

    manager.refresh()

    record = manager.records["d0"]
    assert (record.state, record.error) == (
        "deadline_exceeded",
        "1 resident request(s) remain after the drain deadline",
    )


def test_begin_refuses_a_second_engine_while_one_is_held(router):
    router.lifecycle.begin(["d0"], wave=False, deadline_s=30.0)

    with pytest.raises(LifecycleError, match="already active for d0"):
        router.lifecycle.begin(["d1"], wave=False, deadline_s=30.0)


def test_begin_retries_identity_capture_of_the_same_held_engine(router):
    router.lifecycle.begin(["d0"], wave=False, deadline_s=30.0)

    assert not router.lifecycle.begin(["d0"], wave=False, deadline_s=30.0)


def test_begin_refuses_to_drain_the_last_schedulable_engine(router):
    router.scheduler.eject("p0", "liveness")
    router.scheduler.eject("d1", "liveness")

    with pytest.raises(LifecycleError, match="last schedulable"):
        router.lifecycle.begin(["d0"], wave=False, deadline_s=30.0)


def test_a_validated_engine_returns_to_placement(router):
    manager = router.lifecycle
    manager.begin(["d0"], wave=False, deadline_s=30.0)
    manager.record_old_identity("d0", 1500.0)

    manager.mark_validating(["d0"])
    manager.readmitted(["d0"], passed(["d0"]))

    record = manager.records["d0"]
    assert (record.state, record.new_process_start, record.checks) == ("active", 2000.0, ["health"])
    assert manager.process_starts == {"d0": 2000.0}
    assert "d0" not in router.scheduler.draining
    assert actions(router)[-2:] == ["validation_started", "readmitted"]


def test_a_failed_validation_blocks_the_engine_with_the_failures(router):
    manager = router.lifecycle
    manager.begin(["d0"], wave=False, deadline_s=30.0)
    manager.record_old_identity("d0", 1500.0)
    manager.mark_validating(["d0"])
    outcome = ValidationOutcome()
    outcome.fail("d0", "health did not answer 200")

    manager.validation_failed(outcome)

    assert (manager.records["d0"].state, manager.records["d0"].error) == (
        "blocked",
        "health did not answer 200",
    )


@pytest.mark.parametrize(
    ("identity", "match"),
    [(None, "no recorded pre-restart"), (1500.0, "d0 is draining, expected drained or blocked")],
    ids=["identity", "state"],
)
def test_mark_validating_refuses_an_engine_that_is_not_drained(router, identity, match):
    router.lifecycle.begin(["d0"], wave=False, deadline_s=30.0)
    if identity is None:
        router.lifecycle.records["d0"].state = "blocked"
    else:
        router.monitor.instances["d0"].decode["r1"] = Request("r1", 10)
        router.lifecycle.record_old_identity("d0", identity)

    with pytest.raises(LifecycleError, match=match):
        router.lifecycle.mark_validating(["d0"])


def test_a_whole_wave_holds_the_fleet_until_every_engine_is_readmitted(router):
    manager = router.lifecycle
    manager.begin(ALL, wave=True, deadline_s=30.0)
    assert router.lifecycle_blocked.startswith("whole-wave drain")
    with pytest.raises(LifecycleError, match="one engine set"):
        manager.check_readmission(["d0"], wave=False)

    for iid in ALL:
        manager.record_old_identity(iid, 1500.0)
    assert manager.view()["wave"] == {"id": manager.wave_id, "active": True, "ready_to_stop": True}
    manager.check_readmission(ALL, wave=True)
    manager.mark_validating(ALL)
    manager.readmitted(ALL, passed(ALL))

    assert (manager.wave_id, router.lifecycle_blocked) == ("", "")
    assert "wave_ready_to_stop" in actions(router)
    assert actions(router)[-1] == "wave_readmitted"


def test_opening_waits_for_restart_wave(make_router, write_profiles):
    write_profiles(ALL)
    router = make_router(opening_prefill=2)
    manager = router.lifecycle
    manager.require_restart_wave("test")

    manager.open_when_ready()
    assert router.scheduler.roles.flips == []

    for iid in ALL:
        manager.record_old_identity(iid, 1500.0)
    manager.check_readmission(ALL, wave=True)
    manager.mark_validating(ALL)
    manager.readmitted(ALL, passed(ALL))

    assert [flip.by for flip in router.scheduler.roles.flips] == ["opening"]
    assert not manager.opening_pending


@pytest.mark.parametrize(
    ("engines", "wave", "match"),
    [(ALL, True, "active wave"), (["d0", "d1"], False, "exactly one engine")],
    ids=["no-wave", "two-engines"],
)
def test_check_readmission_refuses_an_engine_set_out_of_shape(router, engines, wave, match):
    with pytest.raises(LifecycleError, match=match):
        router.lifecycle.check_readmission(engines, wave=wave)


@pytest.fixture
def clocked_router(make_router, clock):
    """Router on the fake clock."""
    return make_router(clock=clock)


def test_a_failed_automatic_recovery_is_retried_with_a_growing_wait(clocked_router, clock):
    router = clocked_router
    manager = router.lifecycle
    router.scheduler.eject("d0", "liveness")
    assert manager.start_recovery_validation(["d0"])
    manager.validation_failed(ValidationOutcome())

    assert manager.recovery_held("d0")
    assert manager.retry_later("d0") == RECOVERY_RETRY_S[0]
    assert manager.due_retries() == []
    clock.advance(RECOVERY_RETRY_S[0])
    assert manager.due_retries() == ["d0"]
    manager.retry_started(["d0"])
    assert manager.retry_later("d0") == RECOVERY_RETRY_S[1]


def test_inconclusive_recovery_keeps_backoff_step(clocked_router, clock):
    router = clocked_router
    manager = router.lifecycle
    router.scheduler.eject("d0", "liveness")
    assert manager.start_recovery_validation(["d0"])
    manager.validation_failed(ValidationOutcome())
    manager.retry_later("d0")
    clock.advance(RECOVERY_RETRY_S[0])
    manager.retry_started(["d0"])
    attempts = manager.retries["d0"].attempts

    manager.retry_started(["d0"])
    manager.retry_soon(["d0"])

    assert manager.retries["d0"].attempts == attempts
    assert manager.retry_later("d0") == RECOVERY_RETRY_S[0]
    manager.retry_started(["d0"])
    assert manager.retry_later("d0") == RECOVERY_RETRY_S[attempts + 1]


def test_recovery_validation_needs_an_ejected_engine(router):
    assert not router.lifecycle.start_recovery_validation(["d0"])


def test_recovery_under_the_whole_wave_policy_requires_a_restart_wave(wave_router):
    router = wave_router
    router.scheduler.eject("d0", "liveness")

    assert not router.lifecycle.start_recovery_validation(["d0"])

    assert router.lifecycle_blocked.startswith("whole-wave restart required")
    assert {record.state for record in router.lifecycle.records.values()} == {"blocked"}


def test_lifecycle_handoff_restores_holds_on_a_replacement_router(router, replacement):
    router.lifecycle.begin(["d0"], wave=False, deadline_s=30.0)
    router.lifecycle.record_old_identity("d0", 1500.0)
    router.lifecycle.mark_validating(["d0"])

    replacement.lifecycle.restore(router.lifecycle.handoff())

    record = replacement.lifecycle.records["d0"]
    assert (record.state, record.old_process_start) == ("blocked", 1500.0)
    assert "interrupted" in record.error
    assert "d0" in replacement.scheduler.draining


def test_replacement_router_opens_after_wave(make_router, write_profiles):
    write_profiles(ALL)
    router, replacement = make_router(opening_prefill=2), make_router(opening_prefill=2)
    router.lifecycle.require_restart_wave("test")
    router.lifecycle.open_when_ready()

    replacement.lifecycle.restore(router.lifecycle.handoff())
    manager = replacement.lifecycle
    for iid in ALL:
        manager.record_old_identity(iid, 1500.0)
    manager.check_readmission(ALL, wave=True)
    manager.mark_validating(ALL)
    manager.readmitted(ALL, passed(ALL))

    assert [flip.by for flip in replacement.scheduler.roles.flips] == ["opening"]


def test_handoff_drops_pending_opening_without_wave(make_router):
    router, replacement = make_router(opening_prefill=2), make_router(opening_prefill=2)
    handoff = router.lifecycle.handoff() | {"opening_pending": True}

    replacement.lifecycle.restore(handoff)

    assert not replacement.lifecycle.opening_pending


@pytest.mark.parametrize(
    ("change", "match"),
    [
        pytest.param({"engine_restart_policy": "whole_wave"}, "restart policy", id="policy"),
        pytest.param({"process_starts": {"zz": 1.0}}, "process_starts", id="starts"),
        pytest.param({"records": [{"iid": "zz"}]}, "unknown engine", id="unknown-engine"),
        pytest.param(
            {"records": [{"iid": "d0", "state": "lost"}]}, "requested_at", id="record-fields"
        ),
        pytest.param({"wave_id": "wave-1"}, "every configured engine", id="partial-wave"),
        pytest.param({"opening_pending": "yes"}, "opening_pending", id="opening"),
    ],
)
def test_restore_refuses_a_lifecycle_handoff_it_cannot_trust(router, change, match):
    payload = {**router.lifecycle.handoff(), **change}

    with pytest.raises(LifecycleError, match=match):
        router.lifecycle.restore(payload)


def test_restore_refuses_an_unknown_lifecycle_state(router):
    record = {"iid": "d0", "state": "lost", "requested_at": 1.0, "deadline_at": 2.0}
    payload = {**router.lifecycle.handoff(), "records": [record]}

    with pytest.raises(LifecycleError, match="'lost'"):
        router.lifecycle.restore(payload)


def test_the_lifecycle_document_carries_the_contract_and_router_state(router):
    document = router.lifecycle.document(error="none")

    assert document["schema"] == "narwhal.lifecycle"
    assert document["router"]["controls_fleet"]
    assert document["error"] == "none"
    assert sorted(document["engines"]) == ["d0", "d1", "p0"]


@pytest.mark.parametrize(
    ("spec", "match"),
    [
        pytest.param(EngineSpec("bad id", "http://e:8000"), "iid", id="iid"),
        pytest.param(EngineSpec("e1", "https://e:8000"), "must be an http URL", id="scheme"),
        pytest.param(
            EngineSpec("e1", "http://e:8000", attestation_url="e:8010"),
            "attestation_url",
            id="attestation",
        ),
    ],
)
def test_spec_problem_names_the_invalid_join_field(spec, match):
    assert match in spec_problem(spec)


@pytest.mark.parametrize(
    ("spec", "match"),
    [
        pytest.param(EngineSpec("d0", "http://d9:8000"), "already a member", id="member"),
        pytest.param(EngineSpec("d9", "http://d0:8000/"), "already serves", id="same-url"),
        pytest.param(EngineSpec("d9", "HTTP://d0:8000?"), "already serves", id="normalized-url"),
        pytest.param(EngineSpec("d9", "http://d9:8000"), "attestation_url", id="no-attestation"),
    ],
)
def test_join_refusal_names_why_the_fleet_cannot_take_the_engine(contract_router, spec, match):
    router = contract_router

    assert match in join_refusal(router, spec)


def test_join_refuses_an_engine_that_names_the_attestation_url_of_a_member(contract_router):
    url = "http://d0:8010/v1/attestation"
    first, *rest = contract_router.membership.specs
    contract_router.membership = Membership.initial(
        [dataclasses.replace(first, attestation_url=url), *rest]
    )
    spec = EngineSpec("d9", "http://d9:8000", attestation_url=url)
    variant = EngineSpec("d9", "http://d9:8000", attestation_url="HTTP://d0:8010/v1/attestation?")

    assert "already attests" in join_refusal(contract_router, spec)
    assert "already attests" in join_refusal(contract_router, variant)


def test_join_and_leave_need_a_complete_engine_contract(router):
    spec = EngineSpec("d9", "http://d9:8000", attestation_url="http://d9:8010/v1/attestation")

    assert "engine_contract" in join_refusal(router, spec)
    assert "engine_contract" in leave_refusal(router, "d1")


@pytest.mark.parametrize(
    ("iid", "setup", "match"),
    [
        pytest.param("zz", None, "unknown engine", id="unknown"),
        pytest.param("d1", "hold-d0", "already active for d0", id="held"),
        pytest.param("d1", "min-decode", "min_prefill + min_decode", id="floor"),
    ],
)
def test_leave_refusal_names_why_the_engine_cannot_leave(contract_router, iid, setup, match):
    router = contract_router
    if setup == "hold-d0":
        router.lifecycle.begin(["d0"], wave=False, deadline_s=30.0)

    assert match in leave_refusal(router, iid)


def test_a_drained_leaving_engine_leaves_the_membership(contract_router):
    router = contract_router
    router.lifecycle.begin(["d1"], wave=False, deadline_s=30.0)
    router.lifecycle.records["d1"].leaving = True
    router.lifecycle.record_old_identity("d1", 1500.0)

    assert complete_leaves(router) == ["d1"]

    assert sorted(router.membership.ids) == ["d0", "p0"]
    assert router.membership.generation == 1
    assert router.lifecycle.membership_counts.leaves["left"] == 1
    assert actions(router)[-1] == "left"


def test_a_router_replaced_during_a_whole_fleet_recovery_can_retry_it(router, replacement):
    engines = list(router.membership.ids)
    for iid in engines:
        router.scheduler.eject(iid, "liveness")
        replacement.scheduler.eject(iid, "liveness")
    assert router.lifecycle.start_recovery_validation(engines, wave=True)

    replacement.lifecycle.restore(router.lifecycle.handoff())

    assert replacement.lifecycle_blocked == ""
    assert all(replacement.lifecycle.recovery_held(iid) for iid in engines)
