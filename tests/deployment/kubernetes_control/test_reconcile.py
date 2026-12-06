"""Tests for the outcomes of a reconcile pass: ready, stalled, retrying and stopped."""

from __future__ import annotations

import copy
import json

import pytest

from narwhal.deployment.kubernetes.controller import reconcile
from narwhal.deployment.kubernetes.controller.controller import SECRET
from narwhal.deployment.kubernetes.target.deployment import FLEET, JOB
from narwhal.deployment.spec.fleet_resource.crd import CRD_NAME
from narwhal.runtime.kubernetes_api import (
    LEASE,
    NODE,
    STATEFUL_SET,
    Conflict,
    KubernetesError,
    NotFound,
)
from narwhal.runtime.kubernetes_lease import HELD

from .conftest import (
    FLEET_UID,
    KEY_REPORT,
    NAMESPACE,
    OWNER,
    POLICY,
    condition,
    key_check,
    ready_node,
    status,
)

OTHER_UID = "00000000-0000-4000-8000-0000000000ff"


def reconcile_once(controller):
    """Deliver the pending events and reconcile one fleet."""
    controller.pump()
    return controller.work_once()


def store(api, fleet, **spec):
    """Store the next generation of the fleet with spec changes."""
    edited = copy.deepcopy(fleet)
    edited["spec"].update(spec)
    edited["metadata"]["generation"] = edited["metadata"].get("generation", 1) + 1
    return api.put(FLEET, edited, event="MODIFIED")


def test_a_pass_up_to_access_makes_the_fleet_ready(controller, api, live_fleet, run_directory):
    reconcile_once(controller)

    assert condition(api, "Ready") == (
        "True",
        "Passed",
        "every stage up to access passed; spec.until stops the run there, before router-start",
    )
    assert condition(api, "Stalled")[0] == condition(api, "Reconciling")[0] == "False"
    assert condition(api, "stage.narwhal-inference.com/access")[:2] == ("True", "Passed")
    found = status(api)
    assert (found["stage"], found["observedGeneration"], found["serving"]) == ("access", 1, False)
    assert found["stages"]["access"]["passed"] == 1
    assert json.loads((run_directory / "credential.json").read_text())["control_hmac"] == "f" * 64
    assert (run_directory / reconcile.KEY_CHECK_FILE).is_file()


def test_a_pass_generates_the_fleet_secrets(controller, api, live_fleet):
    reconcile_once(controller)

    for name in ("narwhal-router-token", "narwhal-engine-key", "narwhal-attestation-key"):
        secret = api.get(SECRET, name)
        assert secret["type"] == "Opaque"
        assert secret["metadata"]["ownerReferences"][0]["uid"] == FLEET_UID


def test_a_pass_that_finds_nothing_new_writes_no_status(controller, api, live_fleet):
    reconcile_once(controller)
    api.writes.clear()

    controller.queue.add("narwhal/fleet")
    controller.work_once()

    assert ("patch", "NarwhalFleet", "fleet") not in api.writes
    assert ("create", "Job") not in [write[:2] for write in api.writes]


def binding(api, actions):
    """Store the binding of the admission policy with the validation actions."""
    api.put(
        reconcile.VALIDATING_ADMISSION_POLICY_BINDING,
        {
            "metadata": {"name": POLICY},
            "spec": {"policyName": POLICY, "validationActions": actions},
        },
    )


def router_set(api, fleet):
    """Store a router StatefulSet with a claim template of storage class fast."""
    template = {"metadata": {"name": "router-state"}, "spec": {"storageClassName": "fast"}}
    api.put(
        STATEFUL_SET,
        {
            "metadata": {"name": "router", "ownerReferences": [OWNER]},
            "spec": {"volumeClaimTemplates": [template]},
        },
    )


@pytest.mark.parametrize(
    ("arrange", "reason", "named"),
    [
        pytest.param(
            lambda api, fleet: api.objects.pop(("customresourcedefinitions", CRD_NAME)),
            reconcile.SCHEMA_STALE,
            CRD_NAME,
            id="schema-stale",
        ),
        pytest.param(
            lambda api, fleet: binding(api, ["Warn"]),
            reconcile.POLICY_MISSING,
            POLICY,
            id="policy-warns",
        ),
        pytest.param(
            lambda api, fleet: fleet["spec"]["engines"].update(
                modelVolume={"hostPath": {"path": "/m"}}
            ),
            reconcile.INPUT_REFUSED,
            "hostPath",
            id="model-volume",
        ),
        pytest.param(
            lambda api, fleet: fleet["spec"]["engines"]["resources"].update(
                runtimeClassName="kata"
            ),
            reconcile.INPUT_REFUSED,
            "runtimeClassName",
            id="runtime-class",
        ),
        pytest.param(router_set, reconcile.ROUTER_STORAGE, "storageClassName", id="router-storage"),
    ],
)
def test_a_fleet_that_cannot_run_stalls(controller, api, fleet, arrange, reason, named):
    arrange(api, fleet)
    api.put(FLEET, fleet)

    reconcile_once(controller)

    stalled, found, message = condition(api, "Stalled")
    assert (stalled, found) == ("True", reason)
    assert named in message
    assert condition(api, "Ready")[:2] == ("False", "Stalled")
    assert ("create", "Job") not in [write[:2] for write in api.writes]


def test_a_fleet_of_another_name_stalls(controller, api, fleet):
    fleet["metadata"]["name"] = "other"
    api.put(FLEET, fleet)

    reconcile_once(controller)

    assert condition(api, "Stalled", "other")[:2] == ("True", reconcile.NAME_REFUSED)


def test_a_missing_secret_policy_stalls_a_fleet_with_generated_secrets(controller, api, live_fleet):
    api.objects.pop(("validatingadmissionpolicies", f"{POLICY}-secrets"))

    reconcile_once(controller)

    stalled, reason, message = condition(api, "Stalled")
    assert (stalled, reason) == ("True", reconcile.POLICY_MISSING)
    assert f"{POLICY}-secrets" in message
    assert api.get(SECRET, "narwhal-router-token") is None


@pytest.mark.parametrize(
    ("secret", "reason"),
    [
        pytest.param({"type": "Opaque", "data": {"token": "eA=="}}, "Stalled", id="not-owned"),
        pytest.param(
            {"type": "kubernetes.io/tls", "data": {}, "owner": OWNER},
            "Stalled",
            id="owned-unusable",
        ),
        pytest.param(
            {"type": "Opaque", "owner": {**OWNER, "uid": OTHER_UID}}, "Retrying", id="earlier-fleet"
        ),
    ],
)
def test_a_router_token_secret_the_fleet_cannot_use_holds_the_pass(
    controller, api, live_fleet, secret, reason
):
    secret = dict(secret)
    owner = secret.pop("owner", None)
    metadata = {"name": "narwhal-router-token", "ownerReferences": [owner] if owner else []}
    api.put(SECRET, {"metadata": metadata, **secret})

    reconcile_once(controller)

    assert condition(api, "Ready")[1] == reason
    assert "narwhal-router-token" in condition(api, "Ready")[2]


def test_an_attestation_key_secret_the_fleet_does_not_own_holds_the_pass(
    controller, api, live_fleet
):
    metadata = {"name": "narwhal-attestation-key", "ownerReferences": []}
    api.put(SECRET, {"metadata": metadata, "type": "Opaque", "data": {"key": "eA=="}})

    reconcile_once(controller)

    message = condition(api, "Ready")[2]
    assert "narwhal-attestation-key" in message
    assert "spec." not in message


def test_a_secret_made_meanwhile_retries_the_pass(controller, api, live_fleet):
    api.fail("create", "Secret", Conflict(409, "AlreadyExists", "exists"))

    reconcile_once(controller)

    assert condition(api, "Reconciling")[:2] == ("True", "Retrying")
    assert controller.queue.failures("narwhal/fleet") == 1


def test_an_api_failure_retries_the_pass(controller, api, live_fleet):
    api.fail("create", "Secret", KubernetesError(500, "InternalError", "etcd down"))

    reconcile_once(controller)

    assert condition(api, "Reconciling")[:2] == ("True", "Retrying")
    assert "etcd down" in condition(api, "Reconciling")[2]


def test_a_failed_stage_stalls_the_fleet_until_a_new_request(
    controller, api, live_fleet, run_directory
):
    api.objects.pop(("nodes", "gpu-b"))
    reconcile_once(controller)
    assert condition(api, "Stalled")[:2] == ("True", reconcile.STAGE_FAILED)
    assert "no node gpu-b" in condition(api, "Stalled")[2]
    assert (run_directory / reconcile.STALL_FILE).is_file()

    controller.queue.add("narwhal/fleet")
    api.writes.clear()
    controller.work_once()
    assert api.writes == []

    api.put(NODE, ready_node("gpu-b"))
    fleet = api.get(FLEET, "fleet")
    fleet["metadata"]["annotations"] = {"narwhal-inference.com/requested-at": "now"}
    api.put(FLEET, fleet, event="MODIFIED")
    reconcile_once(controller)
    assert condition(api, "Ready")[0] == "True"
    assert not (run_directory / reconcile.STALL_FILE).exists()


def test_a_weak_engine_key_stalls_the_fleet_without_a_new_key_check(controller, api, live_fleet):
    api.run_job = key_check({**KEY_REPORT, "engine_key_weak": True})
    reconcile_once(controller)
    assert condition(api, "Stalled")[:2] == ("True", reconcile.INPUT_REFUSED)
    assert "spec.engines.apiKeySecret" in condition(api, "Stalled")[2]

    controller.queue.add("narwhal/fleet")
    api.writes.clear()
    controller.work_once()

    assert ("create", "Job") not in [write[:2] for write in api.writes]


def test_a_stopped_fleet_deletes_its_workloads(controller, api, live_fleet, run_directory):
    reconcile_once(controller)
    api.put(STATEFUL_SET, {"metadata": {"name": "engines", "ownerReferences": [OWNER]}})
    store(api, live_fleet, stopped=True)

    reconcile_once(controller)

    assert api.deleted("StatefulSet") == ["engines"]
    assert condition(api, "Stopped")[:2] == ("True", "Stopped")
    assert condition(api, "Ready")[:2] == ("False", "Stopped")
    assert (status(api)["stage"], status(api)["engines"]) == ("stopped", "0/2")


def test_a_stop_during_a_pass_ends_the_pass_as_stopping(controller, api, live_fleet):
    controller.pump()
    publish_deployment = controller.publisher.deployment_status

    def stop_then_publish(deployment):
        if not api.get(FLEET, "fleet")["spec"].get("stopped"):
            store(api, live_fleet, stopped=True)
            controller.pump()
        publish_deployment(deployment)

    controller.publisher.deployment_status = stop_then_publish

    controller.work_once()

    assert condition(api, "Ready") == ("False", "Stopping", "the fleet stops")
    assert condition(api, "Reconciling") == ("True", "Stopping", "the fleet stops")
    assert condition(api, "Stopped") == ("False", "Stopping", "the fleet stops")
    assert status(api)["serving"] is False


def test_a_lost_engine_node_degrades_a_ready_fleet(controller, api, live_fleet):
    reconcile_once(controller)
    api.put(
        NODE,
        {
            "metadata": {"name": "gpu-b"},
            "status": {"conditions": [{"type": "Ready", "status": "False"}]},
        },
    )

    controller.queue.add("narwhal/fleet")
    controller.work_once()

    assert condition(api, "Ready")[:2] == ("False", "EngineNodeNotReady")
    assert condition(api, "EngineNodesReady")[:2] == ("False", "NodeNotReady")
    assert condition(api, "Reconciling")[:2] == ("True", "EngineNodeNotReady")


def test_engines_the_routers_hold_keep_the_fleet_from_ready(controller, api, live_fleet):
    held = json.dumps({"epoch": 3, "engines": {"n1": "failed its health checks"}})
    api.put(
        LEASE,
        {
            "metadata": {"name": "narwhal-router", "annotations": {HELD: held}},
            "spec": {"holderIdentity": "router-0", "leaseTransitions": 3},
        },
    )

    reconcile_once(controller)

    ready, reason, message = condition(api, "Ready")
    assert (ready, reason) == ("False", "EnginesHeld")
    assert "n1 failed its health checks" in message


def test_a_pass_names_the_earlier_runs_it_keeps(controller, api, fleet, state):
    earlier = state / "runs" / NAMESPACE / OTHER_UID
    earlier.mkdir(parents=True)
    fleet["spec"].update(reuseFrom=OTHER_UID, retainRuns=1)
    api.put(FLEET, fleet)

    reconcile_once(controller)

    assert status(api)["previousRuns"] == [OTHER_UID]
    assert earlier.is_dir()


def test_a_pass_reports_the_tree_discover_pinned(controller, api, fleet, run_directory):
    del fleet["spec"]["engines"]["model"]["treeSha256"]
    api.put(FLEET, fleet)
    run_directory.mkdir(mode=0o700, parents=True)
    (run_directory / "model-tree.json").write_text(json.dumps({"tree_sha256": "9" * 64}))

    reconcile_once(controller)

    assert status(api)["model"] == {"treeSha256": "9" * 64}


def test_reconcile_of_a_gone_fleet_writes_nothing(controller, api):
    controller.queue.add("narwhal/fleet")

    assert controller.work_once() is True
    assert api.writes == []


def test_a_fleet_deleted_before_its_status_write_keeps_no_status(controller, api, live_fleet):
    api.objects.pop(("customresourcedefinitions", CRD_NAME))
    api.fail("patch", "NarwhalFleet", NotFound(404, "NotFound", "gone"))

    reconcile_once(controller)

    assert FLEET_UID not in controller.written


def test_a_pass_starts_a_job_that_empties_the_work_tree_of_a_run_it_prunes(
    controller, api, fleet, state, accessed
):
    record = json.loads((accessed.directory / "run.json").read_text())
    earlier = state / "runs" / NAMESPACE / OTHER_UID
    earlier.mkdir(parents=True)
    (earlier / "run.json").write_text(json.dumps({**record, "run_id": "ab" * 16}))
    fleet["spec"].update(retainRuns=1)
    api.put(FLEET, fleet)

    reconcile_once(controller)

    pruning = [job for job in api.list(JOB).items if job["metadata"]["name"].startswith("prune-")]
    assert len(pruning) == 1
    command = pruning[0]["spec"]["template"]["spec"]["containers"][0]["command"][-1]
    assert "find /narwhal-state/deploy/" + "ab" * 16 in command
    assert not earlier.exists()
