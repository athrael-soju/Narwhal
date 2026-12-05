"""Tests for narwhal deploy plan, run, status and down on the Kubernetes target."""

from __future__ import annotations

import json

import pytest

from narwhal import command

from .conftest import UID, condition, stored, write_record
from .test_rollout import manifest, pinned

HELM = {"manager": "helm", "operation": "Update", "fieldsV1": {"f:spec": {}}}
FAILED_STAGE = condition("stage.narwhal-inference.com/access", "False", "Failed", "no GPU node")


@pytest.fixture
def deploy(tmp_path, monkeypatch, capsys, fleet_document):
    """Function that runs a deploy action and returns its exit status, JSON result and stderr."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "fleet.yaml").write_text(json.dumps(fleet_document))

    def run(action: str, *options: str) -> tuple[int, dict, str]:
        argv = ["deploy", action, "--target", "kubernetes", "--run", "run", *options]
        status = command.main([*argv, "--format", "json"])
        out, err = capsys.readouterr()
        return status, json.loads(out.splitlines()[-1]), err

    return run


def live(fleet_document: dict, *conditions: dict, managers: tuple = (), **status) -> dict:
    """Stored fleet with conditions, status fields and managed fields."""
    found = stored(fleet_document, conditions=list(conditions), **status)
    found["metadata"]["managedFields"] = list(managers)
    return found


def bind(tmp_path) -> None:
    """Create a run directory that follows the test fleet."""
    (tmp_path / "run").mkdir(mode=0o700)
    bound = {"namespace": "narwhal", "name": "fleet", "uid": UID, "context": ""}
    (tmp_path / "run/kubernetes-fleet.json").write_text(json.dumps(bound))


def test_plan_dry_runs_the_apply_and_decides_every_stage_of_a_new_fleet(deploy, kubectl):
    status, result, _ = deploy("plan", "--fleet", "fleet.yaml")

    assert (status, result["status"]) == (0, "success")
    assert kubectl.fleet is None
    assert kubectl.applied[0]["spec"]["stopped"] is False
    stages = {row["stage"]: row for row in result["data"]["stages"]}
    assert stages["access"]["reasons"] == ["the namespace holds no fleet yet"]
    assert "model" not in stages


@pytest.mark.parametrize(("recorded", "reasons"), [("1.2.2", ["release changed"]), ("1.2.3", [])])
def test_plan_reruns_the_stages_after_access_for_a_newly_pinned_release(
    deploy, kubectl, fleet_document, tmp_path, recorded, reasons
):
    data = manifest()
    (tmp_path / "manifest.json").write_bytes(data)
    (tmp_path / "fleet.yaml").write_text(json.dumps(pinned(fleet_document, data)))
    kubectl.fleet = live(fleet_document)
    bind(tmp_path)
    write_record(tmp_path / "run", version=recorded)

    status, result, _ = deploy(
        "plan", "--fleet", "fleet.yaml", "--release-manifest", "manifest.json"
    )

    assert status == 0, result
    stages = {row["stage"]: row for row in result["data"]["stages"]}
    assert stages["access"]["reasons"] == ["it has not run"]
    assert stages["discover"]["reasons"] == (reasons or ["it has not run"])


def test_plan_follows_a_fleet_another_manager_owns_without_applying(
    deploy, kubectl, fleet_document
):
    kubectl.fleet = live(fleet_document, managers=(HELM,))

    status, result, _ = deploy("plan", "--fleet", "fleet.yaml")

    assert (status, result["data"]["managers"]) == (0, ["helm (Update)"])
    assert any("helm (Update) owns the fleet's spec" in note for note in result["data"]["notes"])
    assert kubectl.applied == []


def test_plan_reports_a_field_another_manager_took_as_an_apply_conflict(deploy, kubectl):
    kubectl.refusal = 'Apply failed with 1 conflict: conflict with "argocd": .spec.slo'

    status, result, _ = deploy("plan", "--fleet", "fleet.yaml")

    error = result["errors"][0]
    assert (status, error["code"]) == (4, "apply_conflict")
    assert error["context"]["fields"] == [{"manager": "argocd", "field": ".spec.slo"}]


def test_plan_reports_a_fleet_the_api_server_refuses_as_invalid(deploy, kubectl):
    kubectl.refusal = 'The NarwhalFleet "fleet" is invalid: spec.slo.ttftS: Invalid value'

    status, result, err = deploy("plan", "--fleet", "fleet.yaml")

    assert (status, result["status"]) == (2, "invalid_input")
    assert "spec.slo.ttftS" in err


def test_plan_refuses_a_malformed_reuse_uid_before_reaching_the_cluster(deploy, kubectl):
    status, result, _ = deploy("plan", "--fleet", "fleet.yaml", "--reuse-from", "run-1")

    assert status == 2
    assert "--reuse-from run-1" in result["errors"][0]["message"]
    assert kubectl.applied == []


def test_run_applies_the_fleet_and_ends_once_it_is_ready(deploy, kubectl, fleet_document, tmp_path):
    kubectl.fleet = live(fleet_document, condition("Ready"), stage="router-start", engines="2/2")

    status, result, _ = deploy("run", "--fleet", "fleet.yaml")

    assert (status, result["data"]["applied"]) == (0, True)
    assert result["data"]["fleet"]["engines"] == "2/2"
    bound = json.loads((tmp_path / "run/kubernetes-fleet.json").read_text())
    assert (bound["uid"], bound["namespace"]) == (UID, "narwhal")


def test_run_asks_again_for_a_fleet_stalled_on_a_failed_stage(deploy, kubectl, fleet_document):
    stall = {**condition("Stalled", reason="StageFailed"), "lastTransitionTime": "t1"}
    kubectl.fleet = live(fleet_document, stall)

    def recover(annotations: dict) -> None:
        kubectl.fleet["status"]["conditions"] = [condition("Ready")]

    kubectl.answer = recover

    status, _, _ = deploy("run", "--fleet", "fleet.yaml")

    assert status == 0
    assert "narwhal-inference.com/requested-at" in kubectl.patched[0]


@pytest.mark.parametrize(
    ("reason", "status", "code"),
    [("InputRefused", 2, "invalid_input"), ("SecretNotOwned", 4, "operation_failed")],
)
def test_run_reports_a_stalled_fleet_by_its_reason(
    deploy, kubectl, fleet_document, reason, status, code
):
    kubectl.fleet = live(fleet_document, condition("Stalled", reason=reason))

    found, result, err = deploy("run", "--fleet", "fleet.yaml")

    assert (found, result["errors"][0]["code"]) == (status, code)
    assert reason in err


def test_run_follows_a_fleet_another_manager_owns_without_applying(deploy, kubectl, fleet_document):
    kubectl.fleet = live(fleet_document, condition("Ready"), managers=(HELM,))

    status, result, _ = deploy("run", "--fleet", "fleet.yaml")

    assert (status, result["data"]["applied"]) == (0, False)
    assert kubectl.applied == []


def test_status_without_a_run_directory_reports_the_fleets_own_stages(
    deploy, kubectl, fleet_document, tmp_path
):
    kubectl.fleet = live(fleet_document, condition("Ready", "False"), FAILED_STAGE)

    status, result, _ = deploy("status", "--namespace", "narwhal")

    assert status == 1
    [row] = result["data"]["stages"]
    assert (row["stage"], row["status"], row["failure"]) == ("access", "failed", "no GPU node")
    assert not (tmp_path / "run").exists()


def test_status_reports_a_refused_input_over_a_failed_stage(deploy, kubectl, fleet_document):
    stall = condition("Stalled", reason="InputRefused")
    kubectl.fleet = live(fleet_document, stall, FAILED_STAGE)

    status, result, _ = deploy("status", "--namespace", "narwhal")

    assert (status, result["status"]) == (2, "invalid_input")


def test_status_refuses_a_namespace_with_no_fleet(deploy, kubectl):
    status, result, _ = deploy("status", "--namespace", "narwhal")

    assert status == 2
    assert "holds no NarwhalFleet" in result["errors"][0]["message"]


def test_status_of_a_run_directory_reports_the_fleet_it_follows(
    deploy, kubectl, fleet_document, tmp_path
):
    kubectl.fleet = live(fleet_document, condition("Ready"))
    bind(tmp_path)

    status, result, _ = deploy("status")

    assert (status, result["data"]["fleet"]["uid"]) == (0, UID)
    assert result["data"]["evidence"]["files"] == 0


def test_status_reads_the_fleet_file_of_the_current_directory(
    kubectl, fleet_document, tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "narwhal-fleet.yaml").write_text(json.dumps(fleet_document))
    kubectl.fleet = live(fleet_document, condition("Ready"))

    status = command.main(["deploy", "status", "--target", "kubernetes", "--format", "json"])

    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert (status, result["data"]["fleet"]["uid"]) == (0, UID)


@pytest.mark.parametrize(
    ("options", "deleted"), [((), False), (("--delete",), True)], ids=["stop", "delete"]
)
def test_down_stops_the_fleet_and_deletes_it_on_request(
    deploy, kubectl, fleet_document, tmp_path, options, deleted
):
    kubectl.fleet = live(fleet_document, condition("Ready"), condition("Stopped"))
    bind(tmp_path)

    status, result, _ = deploy("down", *options)

    assert (status, result["data"]["stopped"], result["data"]["deleted"]) == (0, True, deleted)
    assert kubectl.applied[-1]["spec"]["stopped"] is True
    assert bool(kubectl.deleted) is deleted


def test_down_refuses_a_fleet_another_manager_owns(deploy, kubectl, fleet_document, tmp_path):
    kubectl.fleet = live(fleet_document, condition("Ready"), managers=(HELM,))
    bind(tmp_path)

    status, result, _ = deploy("down")

    assert status == 2
    assert "set spec.stopped through them" in result["errors"][0]["message"]


def test_down_of_a_namespace_with_no_fleet_stops_nothing(deploy, kubectl, fleet_document, tmp_path):
    kubectl.fleet = live(fleet_document, condition("Ready"))
    bind(tmp_path)
    kubectl.fleet = None

    status, result, _ = deploy("down")

    assert (status, result["data"]["stopped"]) == (0, False)


def test_down_refuses_a_run_directory_that_follows_no_fleet(deploy, kubectl, tmp_path):
    (tmp_path / "run").mkdir(mode=0o700)

    status, result, _ = deploy("down", "--namespace", "narwhal")

    assert status == 2
    assert "follows no NarwhalFleet" in result["errors"][0]["message"]
