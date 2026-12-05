"""Tests for the cluster writes, stop, time limit and records of a Kubernetes deployment."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
from types import SimpleNamespace

import pytest

from narwhal.deployment.kubernetes import jobs
from narwhal.deployment.kubernetes.cluster import ApiCluster
from narwhal.deployment.kubernetes.target import deployment as kubernetes_target
from narwhal.deployment.kubernetes.target.deployment import (
    JOB,
    Topology,
    capable,
    redacted,
)
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.pipeline.deploy_graph import ENGINE
from narwhal.deployment.pipeline.runner.contract import Interrupted
from narwhal.deployment.pipeline.stages import StageTimeout
from narwhal.deployment.provision import reuse
from narwhal.runtime.kubernetes_api import (
    CONFIG_MAP,
    DEPLOYMENT,
    POD,
    STATEFUL_SET,
    Conflict,
    KubernetesError,
    OutcomeUnknown,
)

from .conftest import FLEET_UID, OWNER, add_stage, gate_log

COMPONENT = "app.kubernetes.io/component"
UNKNOWN = OutcomeUnknown(0, "Timeout", "no answer")


@pytest.fixture
def cluster(api):
    """Cluster over the fake API."""
    return ApiCluster(api)  # type: ignore[arg-type]


def owned(name, component="", **metadata):
    """Metadata of an object owned by the fleet."""
    labels = {COMPONENT: component} if component else {}
    return {"metadata": {"name": name, "labels": labels, "ownerReferences": [OWNER], **metadata}}


def config_map(name="settings"):
    """ConfigMap owned by the fleet."""
    return {"apiVersion": "v1", "kind": "ConfigMap", **owned(name)}


def test_apply_retries_a_write_whose_outcome_is_unknown(deployment, api, cluster):
    api.fail("apply", "ConfigMap", UNKNOWN, UNKNOWN)

    deployment.apply(cluster, config_map())

    assert api.get(CONFIG_MAP, "settings") is not None


def test_apply_gives_up_after_its_tries(deployment, api, cluster):
    api.fail("apply", "ConfigMap", UNKNOWN, UNKNOWN, UNKNOWN)

    with pytest.raises(OutcomeUnknown):
        deployment.apply(cluster, config_map())


def test_apply_refuses_an_object_of_no_fleet_kind(deployment, cluster):
    with pytest.raises(ValueError, match="Secret"):
        deployment.apply(cluster, {"apiVersion": "v1", "kind": "Secret", "metadata": {}})


@pytest.mark.parametrize(
    ("metadata", "deleted"),
    [
        pytest.param(owned("settings")["metadata"], ["settings"], id="controlled"),
        pytest.param({"name": "settings"}, [], id="another-owner"),
        pytest.param(
            {**owned("settings")["metadata"], "deletionTimestamp": "now"}, [], id="deleting"
        ),
    ],
)
def test_remove_deletes_an_object_only_the_fleet_controls(
    deployment, api, cluster, metadata, deleted
):
    api.put(CONFIG_MAP, {"metadata": metadata})

    deployment.remove(cluster, CONFIG_MAP, "settings")

    assert api.deleted("ConfigMap") == deleted


def test_remove_reads_the_object_again_after_a_conflict(deployment, api, cluster):
    api.put(CONFIG_MAP, owned("settings"))
    api.fail("delete", "ConfigMap", Conflict(409, "Conflict", "uid changed"))

    deployment.remove(cluster, CONFIG_MAP, "settings")

    assert api.get(CONFIG_MAP, "settings") is None


def test_remove_gives_up_after_its_tries(deployment, api, cluster):
    api.put(CONFIG_MAP, owned("settings"))
    api.fail("delete", "ConfigMap", UNKNOWN, UNKNOWN, UNKNOWN)

    with pytest.raises(OutcomeUnknown):
        deployment.remove(cluster, CONFIG_MAP, "settings")


@pytest.mark.parametrize(("same_uid", "controls"), [(True, True), (False, False)])
def test_controls_follows_a_pod_to_its_statefulset(deployment, api, cluster, same_uid, controls):
    parent = api.put(STATEFUL_SET, owned("engines"))
    uid = parent["metadata"]["uid"] if same_uid else "another"
    reference = {"kind": "StatefulSet", "name": "engines", "uid": uid, "controller": True}
    pod = {"kind": "Pod", "metadata": {"name": "engine-1", "ownerReferences": [reference]}}

    assert deployment.controls(cluster, pod) is controls


def test_stop_deletes_the_routers_first_and_keeps_what_the_fleet_does_not_control(
    deployment, api, cluster
):
    api.put(JOB, owned("gate-job", "gate"))
    api.put(STATEFUL_SET, owned("engines", "engine"))
    api.put(DEPLOYMENT, owned("haproxy", "haproxy"))
    api.put(STATEFUL_SET, owned("router", "router"))
    api.put(CONFIG_MAP, {"metadata": {"name": "admin-settings"}})

    deletions = deployment.stop(cluster)

    assert [d.name for d in deletions] == ["router", "haproxy", "engines", "gate-job"]
    assert api.get(CONFIG_MAP, "admin-settings") is not None


def test_stop_fails_when_the_fleet_pods_stay(deployment, api, cluster):
    api.put(STATEFUL_SET, owned("engines", "engine"))
    reference = {**OWNER, "kind": "NarwhalFleet"}
    api.put(POD, {"metadata": {"name": "engine-1", "ownerReferences": [reference]}})

    with pytest.raises(ValueError, match="stopped fleet's pods"):
        deployment.stop(cluster)


def test_down_stops_the_fleet_the_run_deployed(accessed, api):
    api.put(STATEFUL_SET, owned("router", "router"))

    assert accessed.down() == []
    assert api.deleted("StatefulSet") == ["router"]


def test_down_refuses_an_environment_of_another_fleet(accessed, make_deployment, env):
    other = make_deployment(env={**env, "NARWHAL_KUBERNETES_FLEET_UID": "another"})

    with pytest.raises(ValueError, match="another"):
        other.down()


def test_forget_started_invalidates_the_stages_whose_objects_stop_deleted(accessed):
    add_stage(accessed.directory, "engine-start", "engine-1")

    accessed.forget_started()

    stages = run_record.read(accessed.directory)["stages"]
    assert stages["engine-start[engine-1]"]["status"] == run_record.INVALIDATED
    assert stages["access"]["status"] == run_record.PASSED


def test_check_limit_ends_an_attempt_past_its_limit(deployment, clock, tmp_path):
    deployment.limits.current = jobs.Limit("discover", 60.0, clock() + 60.0, tmp_path)
    beats = []
    deployment.progress = lambda: beats.append(True)

    deployment.pause(30.0)
    assert deployment.limited(1800.0) == 60.0
    deployment.pause(30.0)

    with pytest.raises(StageTimeout):
        deployment.check_limit()
    assert beats == [True, True]


def test_engine_start_names_the_fleet_field_of_an_engine_placed_on_another_node(
    accessed, api, tmp_path
):
    api.put(
        STATEFUL_SET,
        {"metadata": {"name": "engine", "generation": 1}, "status": {"observedGeneration": 1}},
    )
    container = {
        "name": "engine",
        "ready": True,
        "containerID": "containerd://c1",
        "state": {"running": {"startedAt": "2025-01-01T00:00:00Z"}},
    }
    pod = {"metadata": {"name": "engine-2"}, "status": {"containerStatuses": [container]}}
    api.put(POD, {**pod, "spec": {}})
    read = api.get

    def schedule_after_the_first_read(kind, name, **options):
        found = read(kind, name, **options)
        if kind is POD:
            api.put(POD, {**pod, "spec": {"nodeName": "gpu-c"}})
        return found

    api.get = schedule_after_the_first_read
    context = SimpleNamespace(
        instance="engine-2",
        directory=tmp_path,
        previous=None,
        product=lambda *_: {"plan_sha256": "0" * 64},
    )

    with pytest.raises(jobs.GateFailed, match=r"spec\.engines\.nodes\[1\]\.node to gpu-c"):
        accessed.engine_stages.engine_start(context)


def test_placement_names_a_role_with_no_node(deployment):
    assert deployment.placement(["engine-1"]) == {"engine-1": "gpu-a"}

    with pytest.raises(ValueError, match="engine-3"):
        deployment.placement(["engine-1", "engine-3"])


def test_start_roles_reads_the_roles_of_the_routers_fleet_file(accessed):
    assert accessed.start_roles() == {}
    limits = add_stage(accessed.directory, "fleet-limits")
    engines = [{"iid": "n1", "role": "prefill"}, {"iid": "n2"}, {"iid": "router"}]
    (limits / "fleet.json").write_text(json.dumps({"engines": engines}))

    assert accessed.start_roles() == {"engine-1": "prefill", "engine-2": "decode"}


def test_recorded_names_a_stage_that_has_not_passed(accessed):
    with pytest.raises(ValueError, match="discover"):
        accessed.recorded("discover")

    assert accessed.topology_env() == accessed.env


def test_plan_keys_the_recorded_credentials_without_a_key_check(accessed, api, stage_inputs):
    api.writes.clear()

    accessed.runner().plan(stage_inputs, until="access")

    assert api.writes == []


def reused_context(tmp_path):
    """Context of a reused attempt."""
    directory = tmp_path / "run/stages/profile/attempt-2"
    directory.mkdir(parents=True)
    return SimpleNamespace(
        run_id="r" * 32,
        stage="profile",
        instance="",
        attempt=2,
        directory=directory,
        run_directory=tmp_path / "run",
    )


def test_place_reused_copies_the_host_files_through_jobs_it_removes(
    deployment, api, monkeypatch, tmp_path
):
    monkeypatch.setattr(kubernetes_target, "REUSED_CHUNK", 64)
    ran: list[dict] = []
    api.run_job = lambda job: (ran.append(job), ("Complete", gate_log({})))[1]
    context = reused_context(tmp_path)
    files = [
        reuse.Evidence("host/profiles.json", os.urandom(300), 0o600),
        reuse.Evidence("logs/skipped.log", b"x", 0o600),
    ]

    deployment.place_reused(context, files)

    work = "/narwhal-state/deploy/" + "r" * 32 + "/stages/profile/attempt-2"
    scripts = [job["spec"]["template"]["spec"]["containers"][0]["command"][-1] for job in ran]
    assert len(ran) > 1
    assert len({job["metadata"]["name"] for job in ran}) == len(ran)
    assert f"cp /tmp/narwhal-in/chunk {work}/.reused/000000" in scripts[0]
    assert "tarfile" in scripts[-1]
    assert "tarfile" not in scripts[0]
    assert all(
        job["spec"]["template"]["spec"]["volumes"][0]["persistentVolumeClaim"] for job in ran
    )
    assert [item["metadata"]["name"] for item in api.list(JOB).items] == []
    assert list(context.directory.iterdir()) == []


def test_the_reused_archive_unpacks_to_the_files_it_was_packed_from(tmp_path):
    packed = tmp_path / "reused.tar.gz"
    with tarfile.open(packed, "w:gz") as archive:
        member = tarfile.TarInfo("profiles.json")
        member.size, member.mode = 3, 0o600
        archive.addfile(member, io.BytesIO(b"abc"))

    subprocess.run(
        [sys.executable, "-I", "-c", kubernetes_target._UNPACK, str(packed), str(tmp_path / "out")],
        check=True,
    )

    assert (tmp_path / "out/profiles.json").read_bytes() == b"abc"


def test_place_reused_runs_a_job_again_after_an_interruption(
    deployment, api, monkeypatch, tmp_path
):
    answers = iter([Interrupted("the pod was evicted"), None])

    def finish(context, gate, name):
        answer = next(answers)
        if answer is not None:
            raise answer

    monkeypatch.setattr(deployment.gates, "finish_gate", finish)
    api.run_job = lambda job: ("Complete", gate_log({}))

    deployment.place_reused(reused_context(tmp_path), [reuse.Evidence("host/a.json", b"{}", 0o600)])

    assert next(answers, "used") == "used"
    assert [item["metadata"]["name"] for item in api.list(JOB).items] == []


def test_place_reused_runs_no_job_without_host_files(deployment, api):
    deployment.place_reused(object(), [reuse.Evidence("logs/a.log", b"x", 0o600)])

    assert [item["metadata"]["name"] for item in api.list(JOB).items] == []


def test_prune_work_tree_starts_a_job_that_empties_the_tree(deployment, api):
    assert deployment.prune_work_tree(deployment.cluster(None), "ab" * 16) is True

    [name] = [item["metadata"]["name"] for item in api.list(JOB).items]
    job = api.get(JOB, name)
    container = job["spec"]["template"]["spec"]["containers"][0]
    tree = "deploy/" + "ab" * 16
    assert f"find /narwhal-state/{tree} -mindepth 1 -delete" in container["command"][-1]
    assert job["spec"]["ttlSecondsAfterFinished"] == kubernetes_target.PRUNE_TTL_SECONDS
    mounts = {mount["mountPath"]: mount for mount in container["volumeMounts"]}
    assert mounts[f"/narwhal-state/{tree}"]["subPath"] == tree
    assert "subPath" not in mounts["/narwhal-keep"]


def test_prune_work_tree_creates_its_job_without_server_side_apply(deployment, api):
    assert deployment.prune_work_tree(deployment.cluster(None), "ab" * 16) is True
    assert deployment.prune_work_tree(deployment.cluster(None), "ab" * 16) is True

    assert [verb for verb, kind, _ in api.writes if kind == "Job"] == ["create", "create"]


def test_prune_work_tree_reports_a_job_it_could_not_start(deployment, api):
    api.fail("create", "Job", KubernetesError(500, "InternalError", "down"))

    assert deployment.prune_work_tree(deployment.cluster(None), "ab" * 16) is False
    assert deployment.prune_work_tree(deployment.cluster(None), "../etc") is True


def test_redacted_keeps_configmap_content_by_digest():
    objects = [
        {"kind": "ConfigMap", "data": {"a": "secret"}},
        {"kind": "Service", "data": {"a": "b"}},
    ]

    kept = redacted(objects)

    assert (
        kept[0]["data"]["a"] == "2bb80d537b1da3e38bd30361aa855686bde0eacd7162fef6a25fe97bf527a25b"
    )
    assert kept[1] == objects[1]
    assert objects[0]["data"]["a"] == "secret"


def test_the_topology_refuses_an_unknown_scope_relation_and_capability(deployment):
    topology = Topology(deployment)

    assert topology.instances(ENGINE) == ["engine-1", "engine-2"]
    with pytest.raises(ValueError, match="nowhere"):
        topology.instances("nowhere")
    with pytest.raises(ValueError, match="flight"):
        capable(deployment.env, "flight")


def test_owner_names_the_fleet_of_the_environment(deployment):
    assert deployment.owner().uid == FLEET_UID
    assert deployment.fleet().owner == deployment.owner()
