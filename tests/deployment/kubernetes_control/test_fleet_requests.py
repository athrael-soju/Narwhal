"""Test fleet requests and the answers written by the controller."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment.kubernetes import fleet as kubernetes_fleet
from narwhal.deployment.kubernetes.target.deployment import FLEET

from .conftest import add_stage, gate_log, status

NONCE = "0" * 32
STATUS = kubernetes_fleet.Request(NONCE, "status").value()


def request(api, controller, value, answers=None):
    """Annotate the fleet with request `value` and pump the informer."""
    fleet = api.get(FLEET, "fleet")
    fleet["metadata"]["annotations"] = {kubernetes_fleet.FLEET_REQUEST: value}
    if answers is not None:
        fleet["status"] = {"fleetRequests": answers}
    api.put(FLEET, fleet, event="MODIFIED")
    controller.pump()


def answer(api):
    """Read the fleet's answer to request `NONCE`."""
    return next(entry for entry in status(api)["fleetRequests"] if entry["nonce"] == NONCE)


@pytest.fixture
def ran(controller, api, live_fleet):
    """Fleet controller after one pass."""
    controller.pump()
    controller.work_once()
    return controller


def test_a_status_request_answers_with_the_router_result(ran, api, run_directory):
    add_stage(run_directory, "router-start")
    limits = add_stage(run_directory, "fleet-limits")
    (limits / "fleet.json").write_text(json.dumps({"engines": [{"iid": "n1"}]}))
    result = json.dumps({"outcome": "ok", "engines": {}}).encode()
    api.run_job = lambda job: ("Complete", gate_log({"result.json": result}))
    request(api, ran, STATUS)

    assert ran.fleet_requests.fleet_once() == 1

    found = answer(api)
    assert (found["verb"], found["outcome"]) == ("status", "ok")
    assert json.loads(found["result"])["nonce"] == NONCE


@pytest.mark.parametrize(
    ("ran_first", "named"),
    [
        pytest.param(False, "no run record", id="no-record"),
        pytest.param(True, "router-start has not passed", id="no-routers"),
    ],
)
def test_a_request_the_fleet_cannot_serve_is_refused(controller, api, live_fleet, ran_first, named):
    if ran_first:
        controller.pump()
        controller.work_once()
    request(api, controller, STATUS)

    controller.fleet_requests.fleet_once()

    assert named in answer(api)["error"]


def test_a_request_the_last_controller_left_running_is_refused(ran, api):
    drain = kubernetes_fleet.Request(NONCE, "drain", ("n1",)).value()
    request(api, ran, drain, answers=[{"nonce": NONCE, "verb": "drain"}])
    ran.fleet_answers.clear()

    ran.fleet_requests.fleet_once()

    assert "narwhal fleet status" in answer(api)["error"]


def test_an_answered_request_runs_no_job(ran, api):
    request(api, ran, STATUS, answers=[{"nonce": NONCE, "verb": "status", "error": "done"}])
    ran.fleet_answers.clear()
    api.writes.clear()

    ran.fleet_requests.fleet_once()

    assert api.writes == []


@pytest.mark.parametrize(
    ("value", "answered"),
    [
        pytest.param(json.dumps({"nonce": NONCE, "verb": "explode"}), True, id="bad-verb"),
        pytest.param("[]", False, id="no-nonce"),
    ],
)
def test_a_malformed_request_is_refused_by_its_nonce(ran, api, value, answered):
    request(api, ran, value)

    ran.fleet_requests.fleet_once()

    assert any(e["nonce"] == NONCE for e in status(api).get("fleetRequests", [])) is answered


def test_fleet_once_waits_for_a_valid_lease_and_the_request_interval(ran, api, lease, clock):
    request(api, ran, STATUS)
    lease.is_valid = False
    assert ran.fleet_requests.fleet_once() == 0

    lease.is_valid = True
    ran.fleet_requests.fleet_once()
    request(api, ran, kubernetes_fleet.Request("1" * 32, "status").value())
    assert ran.fleet_requests.fleet_once() == 1
    assert len(status(api)["fleetRequests"]) == 1


def test_a_drain_request_logs_the_action_in_the_run_directory(ran, api, run_directory):
    add_stage(run_directory, "router-start")
    result = json.dumps({"outcome": "degraded"}).encode()
    api.run_job = lambda job: ("Complete", gate_log({"result.json": result}))
    request(api, ran, kubernetes_fleet.Request(NONCE, "drain", ("n1",), 30.0).value())

    ran.fleet_requests.fleet_once()

    assert answer(api)["outcome"] == "degraded"
    [line] = (run_directory / "fleet" / "actions.jsonl").read_text().splitlines()
    assert json.loads(line)["nonce"] == NONCE
