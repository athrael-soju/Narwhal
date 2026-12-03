"""Tests for the workstation session: prepare, follow, apply, export and fleet requests."""

from __future__ import annotations

import copy
import hashlib
import json

import pytest

from narwhal.deployment.kubernetes import cli, export
from narwhal.deployment.spec.inputs import InputError

from .conftest import UID, condition, export_log, stored, write_record

ATTEMPT = "stages/discover/attempt-1"
CONFLICT = 'Apply failed with 1 conflict: conflict with "helm" using apps/v1: .spec.until'


def test_prepare_sets_until_reuse_and_running_and_notes_the_ssh_section(fleet_document):
    fleet_document["spec"]["ssh"] = {"hosts": []}

    built = cli.prepare(fleet_document, {}, until="preflight", reuse_from=UID)

    spec = built.fleet["spec"]
    assert (spec["until"], spec["reuseFrom"], spec["stopped"]) == ("preflight", UID, False)
    assert built.dropped == ("spec.ssh",)
    assert "until" not in fleet_document["spec"]


@pytest.mark.parametrize(
    ("change", "options", "cause"),
    [
        ({}, {"until": "trial"}, "--until trial"),
        ({}, {"reuse_from": "run-1"}, "--reuse-from run-1"),
        ({"reuseFrom": "f" * 8 + UID[8:]}, {"reuse_from": UID}, "differs"),
        (
            {"engines": {"modelVolume": {"persistentVolumeClaim": {"claimName": "m"}}}},
            {},
            "MODEL_NAME",
        ),
    ],
    ids=["until", "reuse-uid", "reuse-differs", "inputs"],
)
def test_prepare_names_each_problem_before_the_cluster_is_touched(
    fleet_document, change, options, cause
):
    fleet_document["spec"].update(change)

    with pytest.raises(InputError) as error:
        cli.prepare(fleet_document, {}, **options)

    assert any(cause in problem for problem in error.value.problems)


@pytest.mark.parametrize(
    "volume",
    [
        {"hostPath": {"path": "/srv/models"}},
        {"nfs": {"server": "nfs.lab", "path": "/export/models"}},
        {"csi": {"driver": "csi.example.com", "volumeAttributes": {}}},
    ],
    ids=["host-path", "nfs", "csi"],
)
def test_prepare_admits_the_fleets_own_model_volume_source(fleet_document, volume):
    fleet_document["spec"]["engines"]["modelVolume"] = volume

    built = cli.prepare(fleet_document, {})

    assert built.fleet["spec"]["engines"]["modelVolume"] == volume


def managed(manager: str, operation: str, fields: dict, **extra) -> dict:
    """Managed fields entry of a field manager."""
    return {"manager": manager, "operation": operation, "fieldsV1": fields, **extra}


def test_spec_managers_names_every_other_owner_of_the_spec():
    spec = {"f:spec": {}}
    fleet = {
        "metadata": {
            "managedFields": [
                managed("narwhal-cli", "Apply", spec),
                managed("helm", "Update", spec),
                managed("argocd", "Apply", spec),
                managed("narwhal-controller", "Apply", spec, subresource="status"),
                managed("kubectl", "Update", {"f:metadata": {}}),
            ]
        }
    }

    assert cli.spec_managers(fleet) == ["argocd", "helm (Update)"]
    assert cli.spec_managers(None) == []


def test_summary_reports_the_fleet_identity_and_its_kstatus_conditions(fleet_document):
    live = stored(
        fleet_document,
        stage="router-start",
        engines="2/2",
        serving=True,
        conditions=[condition("Ready"), condition("stage.narwhal-inference.com/access")],
    )

    found = cli.summary(live)

    assert (found["uid"], found["stage"], found["engines"], found["serving"]) == (
        UID,
        "router-start",
        "2/2",
        True,
    )
    assert [c["type"] for c in found["conditions"]] == ["Ready"]


@pytest.mark.parametrize(
    ("name", "allowed"),
    [
        ("run.json", True),
        ("stages/discover/attempt-1/report.json", True),
        ("stages/discover/report.json", False),
        ("RUN.SALT", False),
        ("kubernetes-fleet.json", False),
        ("stages/discover/attempt-1/.report.json.1", False),
        ("stages/../run.json", False),
        ("logs/x/attempt-1/y", False),
    ],
)
def test_exportable_names_only_records_and_attempt_evidence(name, allowed):
    assert cli.exportable(name) is allowed


@pytest.mark.parametrize(
    ("reason", "result"),
    [
        ("InputRefused", ("invalid_input", "invalid_input", 2)),
        ("NameRefused", ("invalid_input", "invalid_input", 2)),
        ("StageFailed", ("error", "operation_failed", 4)),
        ("SchemaStale", ("error", "operation_failed", 4)),
    ],
)
def test_stall_result_reports_a_refused_input_as_invalid(reason, result):
    assert cli.stall_result({"reason": reason}, None) == result


def test_failure_of_finds_nothing_without_a_run_record(run_dir):
    assert cli.failure_of(run_dir) is None


def follow_fleet(fleet_document: dict, *conditions: dict, **status) -> dict:
    """Stored fleet with the conditions and status fields."""
    return stored(fleet_document, conditions=list(conditions), **status)


@pytest.mark.parametrize(
    ("conditions", "stopped", "outcome"),
    [
        ([condition("Ready")], False, "ready"),
        ([condition("Stalled", reason="InputRefused")], False, "stalled"),
        ([condition("Stopped")], True, "stopped"),
        ([condition("Ready", "False")], False, "timeout"),
    ],
    ids=["ready", "stalled", "stopped", "timeout"],
)
def test_follow_ends_once_the_fleet_reaches_an_outcome(
    session, kubectl, fleet_document, conditions, stopped, outcome
):
    kubectl.fleet = follow_fleet(fleet_document, *conditions)

    found = session.follow(uid=UID, stopped=stopped, timeout_s=30)

    assert found.outcome == outcome
    assert session.clock() >= (30 if outcome == "timeout" else 0)


def test_follow_reports_a_fleet_made_again_as_gone(session, kubectl, fleet_document):
    kubectl.fleet = follow_fleet(fleet_document, condition("Ready"))
    kubectl.fleet["metadata"]["uid"] = "another"

    assert session.follow(uid=UID, stopped=False, timeout_s=30).outcome == "gone"


def test_follow_waits_past_the_stall_a_retry_replaced(session, kubectl, fleet_document):
    stall = condition("Stalled", reason="StageFailed")
    kubectl.fleet = follow_fleet(fleet_document, {**stall, "lastTransitionTime": "t1"})

    found = session.follow(uid=UID, stopped=False, timeout_s=10, stale_stall="t1")

    assert found.outcome == "timeout"


def test_follow_announces_each_stage_once_as_it_changes(session, kubectl, fleet_document):
    stage = condition("stage.narwhal-inference.com/discover", "Unknown", "Running")
    kubectl.fleet = follow_fleet(fleet_document, stage)

    session.follow(uid=UID, stopped=False, timeout_s=10)

    assert session.lines == ["discover: running (0/0 passed)"]


def test_retry_asks_the_controller_to_run_a_failed_stage_again(session, kubectl, fleet_document):
    stall = {**condition("Stalled", reason="StageFailed", message="m"), "lastTransitionTime": "t1"}
    kubectl.fleet = follow_fleet(fleet_document, stall)

    assert session.retry(kubectl.fleet) == "t1"
    assert "narwhal-inference.com/requested-at" in kubectl.patched[0]
    assert session.retry(follow_fleet(fleet_document, condition("Ready"))) is None


def test_apply_names_the_fields_another_manager_owns(session, kubectl, fleet_document):
    kubectl.refusal = CONFLICT

    with pytest.raises(cli.FleetConflict, match=r"\.spec\.until \(helm\)") as error:
        session.apply(fleet_document)

    assert error.value.fields == [("helm", ".spec.until")]


def test_stop_applies_the_live_spec_with_stopped_set(session, kubectl, fleet_document):
    kubectl.fleet = follow_fleet(fleet_document)

    session.stop(kubectl.fleet)

    assert kubectl.applied[-1]["spec"] == {**fleet_document["spec"], "stopped": True}


def test_bind_records_the_fleet_and_check_bound_refuses_another(session, kubectl, fleet_document):
    live = follow_fleet(fleet_document)
    session.bind(live)
    other = copy.deepcopy(live)
    other["metadata"]["uid"] = "another"

    session.check_bound(live)
    with pytest.raises(ValueError, match="follows the fleet"):
        session.check_bound(other)
    with pytest.raises(ValueError, match="holds no fleet"):
        session.check_bound(None)
    session.env["NARWHAL_KUBERNETES_NAMESPACE"] = "other"
    with pytest.raises(ValueError, match="in narwhal, not in other"):
        session.check_bound(live)


def test_check_target_refuses_a_run_directory_of_another_target(session, run_dir):
    write_record(run_dir)

    with pytest.raises(ValueError, match="kubernetes run that follows no NarwhalFleet"):
        session.check_target()


@pytest.fixture
def controller_run(tmp_path):
    """Controller run directory with a run record and one attempt that holds a report."""
    root = tmp_path / "controller"
    (root / ATTEMPT).mkdir(parents=True)
    write_record(root)
    (root / ATTEMPT / "report.json").write_text('{"nodes": 2}')
    return root


def serve_export(kubectl, fleet_document: dict, log: str, **answer) -> None:
    """Make the fake kubectl answer an export request with a pod log."""
    data = log.encode()
    kubectl.fleet = follow_fleet(fleet_document, stages={"discover": {"passed": 1}})
    owner = {"kind": "Job", "uid": "job-uid", "controller": True}
    labels = {"batch.kubernetes.io/job-name": "export-1"}
    kubectl.pods["export-pod"] = {"metadata": {"ownerReferences": [owner], "labels": labels}}
    kubectl.logs["export-pod"] = data

    def reply(annotations: dict) -> None:
        request = export.Request.parse(annotations["narwhal-inference.com/export-request"])
        found = {"job": "export-1", "uid": "job-uid", "pod": "export-pod", "size": len(data)}
        found["sha256"] = hashlib.sha256(data).hexdigest()
        kubectl.fleet["status"]["exports"] = [{**found, "nonce": request.nonce, **answer}]

    kubectl.answer = reply


def test_export_copies_the_record_and_each_finished_attempt(
    session, kubectl, fleet_document, controller_run, run_dir
):
    serve_export(kubectl, fleet_document, export_log(controller_run, [ATTEMPT]))

    found = session.export()

    assert found.data() == {"files": 2, "jobs": 1, "too_large": [], "unnamed": 0, "complete": True}
    assert (run_dir / ATTEMPT / "report.json").read_text() == '{"nodes": 2}'
    assert session.held(UID) == {"stages/discover": [1]}
    session.export()
    request = json.loads(kubectl.patched[-1]["narwhal-inference.com/export-request"])
    assert request["held"] == {"stages/discover": [1]}


def test_export_never_replaces_evidence_the_run_directory_holds(
    session, kubectl, fleet_document, controller_run, run_dir
):
    serve_export(kubectl, fleet_document, export_log(controller_run, [ATTEMPT]))
    (run_dir / ATTEMPT).mkdir(parents=True)
    (run_dir / ATTEMPT / "report.json").write_text("{}")

    with pytest.raises(cli.ExportError, match="holds other evidence"):
        session.export()


@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        ({"sha256": "0" * 64}, "differs from the one the controller read"),
        ({"error": "no state volume"}, "no state volume"),
        ({"pod": "other-pod"}, "not the pod of export Job export-1"),
    ],
    ids=["digest", "refused", "other-pod"],
)
def test_export_imports_nothing_the_controller_did_not_vouch_for(
    session, kubectl, fleet_document, controller_run, run_dir, answer, cause
):
    serve_export(kubectl, fleet_document, export_log(controller_run, [ATTEMPT]), **answer)

    with pytest.raises(cli.ExportError, match=cause):
        session.export()

    assert not (run_dir / "run.json").exists()


def test_export_waits_while_the_controller_runs_another_export(
    session, kubectl, fleet_document, controller_run
):
    serve_export(kubectl, fleet_document, export_log(controller_run, [ATTEMPT]))
    reply = kubectl.answer
    busy = []

    def answer(annotations: dict) -> None:
        reply(annotations)
        if not busy:
            busy.append(1)
            kubectl.fleet["status"]["exports"][0]["error"] = export.RUNNING

    kubectl.answer = answer

    assert session.export().files == 2
    assert len(kubectl.patched) == 2
    assert session.clock() == export.EXPORT_INTERVAL_SECONDS


def test_export_of_a_fleet_with_no_stage_copies_nothing(session, kubectl, fleet_document):
    kubectl.fleet = follow_fleet(fleet_document)

    assert session.export().files == 0
    assert kubectl.patched == []


def serve_fleet_request(kubectl, fleet_document: dict, **answer) -> None:
    """Make the fake kubectl answer a fleet request."""
    kubectl.fleet = follow_fleet(fleet_document)

    def reply(annotations: dict) -> None:
        nonce = json.loads(annotations["narwhal-inference.com/fleet-request"])["nonce"]
        kubectl.fleet["status"]["fleetRequests"] = [{"nonce": nonce, **answer}]

    kubectl.answer = reply


def test_fleet_request_returns_the_controllers_result_document(session, kubectl, fleet_document):
    serve_fleet_request(kubectl, fleet_document, result='{"outcome": "drained"}')

    request, document = session.fleet_request("drain", ["n2"], 120.0, 60)

    assert (request.verb, request.engines, document) == ("drain", ("n2",), {"outcome": "drained"})


@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        ({"error": "router-check failed"}, "router-check failed"),
        ({"result": "[1]"}, "no result document"),
        ({"result": "{"}, "no result document"),
    ],
    ids=["refused", "not-object", "not-json"],
)
def test_fleet_request_raises_what_the_controller_answered(
    session, kubectl, fleet_document, answer, cause
):
    serve_fleet_request(kubectl, fleet_document, **answer)

    with pytest.raises(cli.FleetRequestError, match=cause):
        session.fleet_request("status", [], None, 60)


def test_fleet_request_times_out_without_an_answer(session, kubectl, fleet_document):
    kubectl.fleet = follow_fleet(fleet_document)

    with pytest.raises(cli.FleetRequestError, match="did not answer") as error:
        session.fleet_request("status", [], None, 3)

    assert error.value.timeout is True
