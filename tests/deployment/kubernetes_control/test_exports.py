"""Tests for the export requests served by the controller."""

from __future__ import annotations

import base64
import hashlib

import pytest

from narwhal.deployment.kubernetes import export as kubernetes_export
from narwhal.deployment.kubernetes.target.deployment import CONFIG_MAP, FLEET, JOB
from narwhal.runtime.kubernetes_api import POD, KubernetesError, LogTooLarge, WatchEvent

from .conftest import FLEET_UID, job_pod, status

NONCE = "0" * 32
SECOND = "1" * 32


def request_export(api, controller, value):
    """Annotate the fleet with an export request and deliver the event."""
    fleet = api.get(FLEET, "fleet")
    fleet["metadata"]["annotations"] = {kubernetes_export.EXPORT_REQUEST: value}
    api.put(FLEET, fleet, event="MODIFIED")
    controller.pump()


def exports(api):
    """Export answers in the fleet status by nonce."""
    return {entry["nonce"]: entry for entry in status(api).get("exports", [])}


@pytest.fixture
def ran(controller, api, live_fleet):
    """Controller after one pass, on an API that leaves new Jobs running."""
    controller.pump()
    controller.work_once()
    api.run_job = None
    return controller


def test_an_export_request_ends_with_the_digest_of_its_pod_log(ran, api):
    api.run_job = lambda job: ("Complete", "narwhal-export {}\n")
    request_export(api, ran, kubernetes_export.Request(NONCE).value())

    assert ran.exports.export_once() == 1

    answer = exports(api)[NONCE]
    assert answer["job"] == kubernetes_export.job_name(FLEET_UID, NONCE)
    assert answer["sha256"] == hashlib.sha256(b"narwhal-export {}\n").hexdigest()
    assert answer["size"] == len(b"narwhal-export {}\n")
    assert answer["pod"] == f"{answer['job']}-pod"


def test_an_export_job_reads_its_parts_from_config_maps_it_owns(ran, api):
    request_export(api, ran, kubernetes_export.Request(NONCE).value())

    ran.exports.export_once()

    job = api.get(JOB, kubernetes_export.job_name(FLEET_UID, NONCE))
    part = api.get(CONFIG_MAP, kubernetes_export.part_name(job["metadata"]["name"], 0))
    volumes = job["spec"]["template"]["spec"]["volumes"]
    assert [volume["configMap"]["name"] for volume in volumes] == [part["metadata"]["name"]]
    assert part["metadata"]["ownerReferences"][0]["uid"] == job["metadata"]["uid"]
    assert kubernetes_export.SUMMARY.encode() in base64.b64decode(part["binaryData"]["part"])


def test_an_export_whose_parts_are_refused_deletes_its_job_and_answers_the_error(ran, api):
    api.fail("create", "ConfigMap", KubernetesError(500, "InternalError", "etcd is down"))
    request_export(api, ran, kubernetes_export.Request(NONCE).value())

    ran.exports.export_once()

    assert "were not created" in exports(api)[NONCE]["error"]
    assert api.get(JOB, kubernetes_export.job_name(FLEET_UID, NONCE)) is None


def test_an_export_job_runs_until_its_pod_ends(ran, api):
    request_export(api, ran, kubernetes_export.Request(NONCE).value())
    ran.exports.export_once()
    answer = exports(api)[NONCE]
    assert set(answer) == {"nonce", "job", "uid"}

    api.put(POD, job_pod(api.get(JOB, answer["job"]), "Failed"))
    ran.exports.export_once()

    assert "failed" in exports(api)[NONCE]["error"]


@pytest.mark.parametrize(
    ("arrange", "error"),
    [
        pytest.param(
            lambda api, job: api.objects.pop(("jobs", job["metadata"]["name"])),
            "is gone",
            id="job-gone",
        ),
        pytest.param(
            lambda api, job: api.put(
                JOB, {**job, "status": {"conditions": [{"type": "Failed", "status": "True"}]}}
            ),
            "failed",
            id="job-failed",
        ),
        pytest.param(
            lambda api, job: [
                api.put(
                    POD,
                    {
                        **job_pod(job, "Running"),
                        "metadata": {**job_pod(job, "Running")["metadata"], "name": name},
                    },
                )
                for name in ("a", "b")
            ],
            "more than one pod",
            id="two-pods",
        ),
        pytest.param(
            lambda api, job: [
                api.put(POD, job_pod(job, "Succeeded")),
                api.fail("log", "Pod", LogTooLarge(0, "LogTooLarge", "large")),
            ],
            "logged more than",
            id="log-too-large",
        ),
    ],
)
def test_an_export_job_that_delivers_nothing_ends_in_an_error(ran, api, arrange, error):
    request_export(api, ran, kubernetes_export.Request(NONCE).value())
    ran.exports.export_once()
    arrange(api, api.get(JOB, exports(api)[NONCE]["job"]))

    ran.exports.export_once()

    assert error in exports(api)[NONCE]["error"]


def test_a_second_export_waits_for_the_running_one(ran, api, clock):
    request_export(api, ran, kubernetes_export.Request(NONCE).value())
    ran.exports.export_once()
    request_export(api, ran, kubernetes_export.Request(SECOND).value())

    ran.exports.export_once()
    assert SECOND not in exports(api)

    clock.now += kubernetes_export.EXPORT_INTERVAL_SECONDS
    ran.exports.export_once()
    assert exports(api)[SECOND]["error"] == kubernetes_export.RUNNING


def test_an_export_before_the_first_run_record_is_refused(controller, api, live_fleet):
    request_export(api, controller, kubernetes_export.Request(NONCE).value())

    controller.exports.export_once()

    assert "no run record" in exports(api)[NONCE]["error"]


@pytest.mark.parametrize(
    ("value", "answered"),
    [
        pytest.param(f'{{"nonce": "{NONCE}", "held": 5}}', True, id="malformed-with-nonce"),
        pytest.param("{", False, id="malformed"),
    ],
)
def test_a_malformed_export_request_is_answered_by_its_nonce(
    controller, api, live_fleet, value, answered
):
    request_export(api, controller, value)

    controller.exports.export_once()

    assert (NONCE in exports(api)) is answered


def test_an_export_job_another_client_made_is_refused(ran, api):
    api.put(JOB, {"metadata": {"name": kubernetes_export.job_name(FLEET_UID, NONCE)}})
    request_export(api, ran, kubernetes_export.Request(NONCE).value())

    ran.exports.export_once()

    assert "already exists" in exports(api)[NONCE]["error"]


def test_an_export_job_the_api_refuses_ends_in_an_error(ran, api):
    api.fail("create", "Job", KubernetesError(403, "Forbidden", "quota"))
    request_export(api, ran, kubernetes_export.Request(NONCE).value())

    ran.exports.export_once()

    assert "quota" in exports(api)[NONCE]["error"]


def test_an_export_request_that_meets_an_api_error_is_tried_again(ran, api, clock):
    api.fail("list", "Job", KubernetesError(503, "ServiceUnavailable", "restarting"))
    request_export(api, ran, kubernetes_export.Request(NONCE).value())
    ran.exports.export_once()
    assert NONCE not in exports(api)
    api.failures.clear()
    clock.now += kubernetes_export.EXPORT_INTERVAL_SECONDS

    assert ran.exports.export_once() == 1

    assert exports(api)[NONCE]["job"] == kubernetes_export.job_name(FLEET_UID, NONCE)


def test_export_once_waits_for_a_valid_lease(ran, api, lease):
    request_export(api, ran, kubernetes_export.Request(NONCE).value())
    lease.is_valid = False

    assert ran.exports.export_once() == 0


def test_a_deleted_fleet_drops_its_export_request(ran, api):
    request_export(api, ran, kubernetes_export.Request(NONCE).value())
    api.events.append(WatchEvent("DELETED", api.objects.pop(("narwhalfleets", "fleet"))))
    ran.pump()

    assert ran.exports.export_once() == 0
