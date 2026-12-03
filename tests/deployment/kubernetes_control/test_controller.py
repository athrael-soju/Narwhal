"""Tests for leader election, fleet events, pass interruption and export answers."""

from __future__ import annotations

import copy
import logging

import pytest

from narwhal.deployment.kubernetes.controller import controller as controller_module
from narwhal.deployment.kubernetes.controller.passes import Outcome, Pass
from narwhal.deployment.kubernetes.graph import KUBERNETES_GRAPH
from narwhal.deployment.kubernetes.target.deployment import FLEET
from narwhal.deployment.spec.fleet_resource.identity import STAGES
from narwhal.runtime.kubernetes_api import KubernetesError, NotFound
from narwhal.runtime.kubernetes_lease import LeaseError

from .conftest import FLEET_UID

KEY = "narwhal/fleet"


def stuck(controller, clock):
    """Advance the clock past the progress limit of a pass."""
    controller.progress_at = clock()
    clock.now += controller_module.PROGRESS_SECONDS + 1


def test_elect_claims_the_lease_this_controller_does_not_own(controller, lease):
    lease.owned = False

    assert controller.elect() is True
    assert (lease.claims, lease.renewals) == (1, 0)


def test_elect_renews_the_lease_this_controller_owns(controller, lease):
    assert controller.elect() is True
    assert (lease.claims, lease.renewals) == (0, 1)


def test_elect_reports_the_lease_after_a_lease_error(controller, lease):
    lease.owned, lease.is_valid, lease.error = False, False, LeaseError("conflict")

    assert controller.elect() is False


def test_a_stuck_pass_stops_the_lease_renewals(controller, lease, clock):
    stuck(controller, clock)

    controller.renew()

    assert controller.elect() is True
    assert controller.stuck() is True
    assert lease.renewals == 0


def test_progress_keeps_a_running_pass_alive(controller, lease, clock):
    controller.progress_at = clock()
    clock.now += controller_module.PROGRESS_SECONDS + 1
    controller.progress()

    controller.renew()

    assert lease.renewals == 1


def test_renew_survives_a_lease_error(controller, lease):
    lease.error = LeaseError("unreachable")

    controller.renew()

    assert lease.renewals == 1


@pytest.mark.parametrize(("valid", "exits"), [(True, []), (False, [1])])
def test_fence_ends_the_process_once_the_lease_is_lost(controller, lease, valid, exits):
    lease.is_valid = valid

    controller.fence()

    assert controller.exits == exits


def test_work_once_waits_for_a_valid_lease(controller, lease, live_fleet):
    controller.pump()
    lease.is_valid = False

    assert controller.work_once() is False
    assert len(controller.queue) == 1


def test_work_once_finds_no_work_in_an_empty_queue(controller):
    assert controller.work_once() is False


def test_work_once_reconciles_a_listed_fleet(controller, api, live_fleet):
    controller.pump()

    assert controller.work_once() is True
    assert api.objects[("narwhalfleets", "fleet")]["status"]["stage"] == "access"


def test_an_unchanged_fleet_event_queues_no_work(controller, api, live_fleet):
    controller.pump()
    controller.work_once()
    api.events.append(controller_module.WatchEvent("MODIFIED", api.get(FLEET, "fleet")))

    controller.pump()

    assert len(controller.queue) == 0


def test_a_deleted_fleet_drops_what_the_controller_holds_of_it(controller, api, live_fleet):
    controller.pump()
    controller.work_once()
    deleted = api.objects.pop(("narwhalfleets", "fleet"))
    api.events.append(controller_module.WatchEvent("DELETED", deleted))

    controller.pump()

    assert FLEET_UID not in controller.written
    assert FLEET_UID not in controller.ready
    assert controller.work_once() is True


def running_pass(controller, stage_inputs):
    """Pass in progress with the digests of the stage inputs."""
    digests = {name: value.digest for name, value in stage_inputs.items()}
    controller.current_pass = Pass(KEY, FLEET_UID, 1, digests)
    return controller.current_pass


def edit(api, controller, fleet, **spec):
    """Store generation 2 of the fleet with spec changes and deliver the event."""
    edited = copy.deepcopy(fleet)
    edited["metadata"]["generation"] = 2
    edited["spec"].update(spec)
    api.put(FLEET, edited, event="MODIFIED")
    controller.pump()


def test_an_edit_of_an_input_cancels_the_stages_it_reruns(
    controller, api, live_fleet, stage_inputs
):
    controller.pump()
    running = running_pass(controller, stage_inputs)

    edit(api, controller, live_fleet, slo={"ttftS": "3.0", "tpotS": "0.1"})

    reruns = {rerun.stage for rerun in KUBERNETES_GRAPH.reruns("slo")}
    assert reruns
    assert all(running.stop.cancelled(stage) for stage in reruns)
    assert not running.stop.cancelled("access")


@pytest.mark.parametrize(
    ("spec", "cancelled"),
    [
        pytest.param({"stopped": True}, True, id="stopped"),
        pytest.param({"retainRuns": 5}, False, id="no-input"),
        pytest.param({"engines": {}}, False, id="refused"),
    ],
)
def test_an_edit_during_a_pass_stops_the_pass(
    controller, api, live_fleet, stage_inputs, spec, cancelled
):
    controller.pump()
    running = running_pass(controller, stage_inputs)

    edit(api, controller, live_fleet, **spec)

    assert running.stop.requested
    assert running.stop.cancelled("access") is cancelled


def test_a_fleet_made_again_under_its_name_cancels_the_running_pass(
    controller, api, live_fleet, stage_inputs
):
    controller.pump()
    running = running_pass(controller, stage_inputs)
    again = copy.deepcopy(live_fleet)
    again["metadata"]["uid"] = "99999999-2222-3333-4444-555555555555"

    api.put(FLEET, again, event="MODIFIED")
    controller.pump()

    assert all(running.stop.cancelled(stage) for stage in STAGES)


def export_answer(nonce, **fields):
    """Export answer with a nonce."""
    return {"nonce": nonce, **fields}


def test_answer_writes_the_export_answer_in_the_status(controller, api, live_fleet):
    controller.answer(live_fleet, export_answer("n1", error="refused"))

    assert api.objects[("narwhalfleets", "fleet")]["status"]["exports"] == [
        {"nonce": "n1", "error": "refused"}
    ]


def test_answer_deletes_the_job_of_a_dropped_answer(controller, api, live_fleet):
    for n in range(4):
        controller.answer(
            live_fleet, export_answer(f"n{n}", job=f"export-{n}", uid=f"u{n}", sha256="0")
        )
    api.put(
        controller_module.kubernetes_target.JOB, {"metadata": {"name": "export-0", "uid": "u0"}}
    )

    controller.answer(live_fleet, export_answer("n4", error="refused"))

    nonces = [
        entry["nonce"] for entry in api.objects[("narwhalfleets", "fleet")]["status"]["exports"]
    ]
    assert nonces == ["n1", "n2", "n3", "n4"]
    assert api.deleted("Job") == ["export-0"]


@pytest.mark.parametrize(
    ("error", "written"),
    [
        pytest.param(NotFound(404, "NotFound", "gone"), {}, id="fleet-gone"),
        pytest.param(KubernetesError(500, "InternalError", "down"), None, id="api-down"),
    ],
)
def test_answer_survives_a_failed_status_write(controller, api, live_fleet, error, written):
    controller.written[FLEET_UID] = {}
    api.fail("patch", "NarwhalFleet", error)

    controller.answer(live_fleet, export_answer("n1", error="refused"))

    assert controller.written[FLEET_UID] == written


def test_log_pass_logs_a_repeated_outcome_once_and_then_a_count(
    controller, live_fleet, clock, caplog
):
    caplog.set_level(logging.INFO, logger="narwhal.kubernetes_controller")
    controller.log_pass(live_fleet, Outcome())
    controller.log_pass(live_fleet, Outcome())
    assert len(caplog.records) == 1

    clock.now += controller_module.HEARTBEAT_SECONDS
    controller.log_pass(live_fleet, Outcome())

    assert len(caplog.records) == 2
    assert controller.changed(FLEET_UID, Outcome(retrying="lost")) is True
