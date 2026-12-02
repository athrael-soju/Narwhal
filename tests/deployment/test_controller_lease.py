"""The fleet controller's lease, stall detection and progress reporting."""

import base64
import json
import signal
import unittest
from typing import Any
from unittest.mock import patch

from narwhal.deployment import kubernetes_controller
from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes import target as kubernetes_target
from narwhal.deployment.kubernetes_controller import (
    VALIDATING_ADMISSION_POLICY_BINDING,
    Controller,
)
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.spec import fleet_resource
from narwhal.runtime.control_token import ROUTER_TOKEN_ENV
from tests.deployment.controllers import (
    POLICY,
    ControllerTest,
    Crash,
    Exited,
    store_kind,
)
from tests.deployment.kubernetes_cluster import (
    CRD,
    JOB,
    LEASE,
    NAMESPACE,
    POD,
)


class StallTests(ControllerTest):
    def test_a_stale_crd_schema_stalls_the_fleet_before_anything_runs(self):
        crd = self.store.get(CRD, None, fleet_resource.CRD_NAME)
        crd["spec"]["versions"][0]["additionalPrinterColumns"] = []
        self.store.put(crd)
        self.work(self.leader())
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "SchemaStale"))
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "False")
        self.assertEqual(self.rig.workloads, [])
        self.assertEqual(self.status()["observedGeneration"], 1)

    def test_a_missing_admission_policy_stalls_the_fleet_before_anything_runs(self):
        self.store.remove(store_kind(VALIDATING_ADMISSION_POLICY_BINDING), None, POLICY)
        self.work(self.leader())
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "AdmissionPolicyMissing"))
        self.assertEqual(self.rig.workloads, [])

    def test_a_model_volume_the_admin_does_not_allow_is_refused(self):
        self.edit(
            {
                "engines": {
                    "modelVolume": {"persistentVolumeClaim": None, "hostPath": {"path": "/models"}}
                }
            }
        )
        since = len(self.rig.requests)
        self.work(self.leader())
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "InputRefused"))
        self.assertIn(
            "engines.modelVolume.hostPath: the cluster admin allows only persistentVolumeClaim",
            stalled["message"],
        )
        self.assertEqual(self.rig.workloads, [])
        writes = {resource for _, _, resource in self.writes(since)}
        self.assertEqual(writes, {"leases", f"{fleet_resource.PLURAL}/status"})

    def test_a_control_token_in_the_engine_keys_secret_key_is_refused(self):
        token = self.fleet()["spec"]["controlTokenSecret"]
        self.edit({"engines": {"apiKeySecret": dict(token)}})
        self.work(self.leader())
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "InputRefused"))
        self.assertIn("keep the control token in its own Secret", stalled["message"])
        self.assertEqual(self.rig.workloads, [])

    def test_a_new_control_token_secret_restarts_only_the_routers(self):
        controller = self.ready()
        before = {key: entry["directory"] for key, entry in self.record()["stages"].items()}
        self.store.create(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "router-token-v2", "namespace": NAMESPACE},
                "data": {"token": base64.b64encode(b"e5" * 32).decode()},
            }
        )
        self.rig.control_secret = {"name": "router-token-v2", "key": "token"}
        self.edit({"controlTokenSecret": {"name": "router-token-v2"}})
        self.ready(controller)
        after = {key: entry["directory"] for key, entry in self.record()["stages"].items()}
        self.assertEqual({key for key in after if after[key] != before.get(key)}, {"router-start"})
        [router] = [obj for obj in self.derived() if obj["metadata"]["name"] == "router"]
        env = router["spec"]["template"]["spec"]["containers"][0]["env"]
        [token] = [item for item in env if item["name"] == ROUTER_TOKEN_ENV]
        self.assertEqual(token["valueFrom"]["secretKeyRef"]["name"], "router-token-v2")

    def test_a_runtime_class_the_admin_does_not_list_is_refused(self):
        self.edit({"engines": {"resources": {"runtimeClassName": "unlisted"}}})
        self.work(self.leader())
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual(stalled["reason"], "InputRefused")
        self.assertIn("runtimeClassName", stalled["message"])
        self.assertEqual(self.rig.workloads, [])

    def test_a_router_storage_change_stalls_instead_of_failing_each_apply(self):
        controller = self.ready()
        since = len(self.rig.requests)
        jobs = len(self.rig.kinds)
        self.edit({"routers": {"size": "2Gi"}})
        self.work(controller)
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "RouterStorageImmutable"))
        self.assertIn("spec.routers.size is 2Gi", stalled["message"])
        self.assertIn("router-state-router-0", stalled["message"])
        self.assertEqual(self.rig.kinds[jobs:], [])
        self.assertNotIn(("apply", "apps", "statefulsets"), self.writes(since))
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(self.rig.kinds[jobs:], [])
        self.edit({"routers": {"size": "1Gi"}})
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())

    def test_a_stall_file_behind_a_link_is_not_read(self):
        controller = self.ready()
        forged = self.root / "forged.json"
        forged.write_text(json.dumps({"generation": 1, "requested_at": "", "message": "forged"}))
        (self.directory() / kubernetes_controller.STALL_FILE).symlink_to(forged)
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")

    def test_a_run_directory_other_users_may_write_is_refused_before_its_files_are_read(self):
        directory = self.directory()
        directory.mkdir(parents=True, mode=0o700)
        stall = {"generation": 1, "requested_at": "", "message": "written by another user"}
        (directory / kubernetes_controller.STALL_FILE).write_text(json.dumps(stall))
        directory.chmod(0o777)
        self.work(self.leader())
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
        reconciling = self.condition(fleet_resource.RECONCILING)
        self.assertEqual(reconciling["reason"], "Retrying")
        self.assertIn("chmod 700", reconciling["message"])
        self.assertEqual(self.rig.workloads, [])

    def test_router_storage_compares_quantities_by_value(self):
        live = {
            "spec": {
                "volumeClaimTemplates": [
                    {
                        "metadata": {"name": objects.ROUTER_VOLUME},
                        "spec": {
                            "storageClassName": "local",
                            "resources": {"requests": {"storage": "1Gi"}},
                        },
                    }
                ]
            }
        }
        change = kubernetes_controller.router_storage_change
        self.assertIsNone(change(live, {"storageClassName": "local", "size": "1024Mi"}))
        self.assertIn("storageClassName", change(live, {"storageClassName": "fast", "size": "1Gi"}))
        self.assertIn("size", change(live, {"storageClassName": "local", "size": "1G"}))

    def test_router_storage_refuses_moving_between_a_claim_and_an_empty_dir(self):
        claimed = {
            "spec": {
                "volumeClaimTemplates": [
                    {
                        "metadata": {"name": objects.ROUTER_VOLUME},
                        "spec": {
                            "storageClassName": "nfs",
                            "resources": {"requests": {"storage": "1Gi"}},
                        },
                    }
                ]
            }
        }
        change = kubernetes_controller.router_storage_change
        message = change(claimed, {"size": "1Gi"})
        self.assertIn("spec.routers.storageClassName is unset", message)
        self.assertIn("router-state-router-0, router-state-router-1", message)
        self.assertIn("storageClassName is unset", change(claimed, {}))
        unclaimed = {"spec": {"template": {}}}
        self.assertIsNone(change(unclaimed, {}))
        self.assertIsNone(change(unclaimed, {"size": "2Gi"}))
        message = change(unclaimed, {"storageClassName": "local", "size": "1Gi"})
        self.assertIn("storageClassName is local, and the router volumes are emptyDir", message)

    def test_a_fleet_without_the_routers_block_is_checked_against_the_router_claims(self):
        controller = self.ready()
        since = len(self.rig.requests)
        self.edit({"routers": None})
        self.work(controller)
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "RouterStorageImmutable"))
        self.assertIn("storageClassName is unset", stalled["message"])
        self.assertNotIn(("apply", "apps", "statefulsets"), self.writes(since))


class LeaseTests(ControllerTest):
    def test_only_the_lease_holder_acts(self):
        leader = self.leader("controller-a")
        other = self.controller("controller-b")
        since = len(self.rig.requests)
        self.assertFalse(other.elect())
        other.pump()
        self.assertFalse(other.work_once())
        self.ready(leader)
        jobs = len(self.rig.kinds)
        since = len(self.rig.requests)
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        other.informer.resync()
        other.pump()
        self.assertFalse(other.elect())
        self.assertFalse(other.work_once())
        self.assertEqual(self.writes(since), [])
        self.assertEqual(self.rig.kinds[jobs:], [])
        lease = self.store.get(LEASE, NAMESPACE, fleet_resource.CONTROLLER_LEASE)
        self.assertEqual(lease["spec"]["holderIdentity"], "controller-a")

    def test_a_holder_stops_acting_before_another_can_take_the_lease(self):
        # client-go's timings: a 15 s lease, renewed within 10 s.
        first = self.controller("controller-a", ttl=kubernetes_controller.LEASE_SECONDS)
        second = self.controller("controller-b", ttl=kubernetes_controller.LEASE_SECONDS)
        first.elect()
        for _ in range(8):
            self.store.clock.advance(kubernetes_controller.RETRY_SECONDS)
            first.elect()
        self.assertTrue(first.lease.valid())
        self.assertFalse(second.elect())
        self.store.clock.advance(kubernetes_controller.RENEW_DEADLINE_SECONDS)
        with self.assertRaises(Exited):
            first.fence()
        self.assertEqual(self.exits, [("controller-a", 1)])
        self.assertFalse(second.elect())
        self.store.clock.advance(
            kubernetes_controller.LEASE_SECONDS - kubernetes_controller.RENEW_DEADLINE_SECONDS
        )
        self.assertTrue(second.elect())
        self.assertFalse(first.work_once())

    def test_a_write_after_the_lease_is_lost_mid_pass_is_never_sent(self):
        controller = self.leader()
        self.rig.hold = {"profile"}
        lost: list[int] = []
        valid = patch.object(controller.lease, "valid", return_value=False)

        def lose() -> None:
            if self.held("profile") and not lost:
                lost.append(len(self.rig.requests))
                valid.start()
                self.addCleanup(valid.stop)
                self.rig.hold = set()

        self.rig.on_tick = lose
        controller.pump()
        with self.assertRaises(kubernetes_controller.LeaseLost):
            controller.work_once()
        self.rig.on_tick = None
        self.assertEqual(self.writes(lost[0]), [])
        self.assertIn(("controller-a", "write"), self.exits)

    def crash_at(self, controller: Controller, kind: str) -> bytes:
        saved: dict[str, bytes] = {}

        def crash() -> None:
            if self.held(kind) and not saved:
                saved["record"] = (self.directory() / "run.json").read_bytes()
                raise Crash

        self.rig.on_tick = crash
        with self.assertRaises(Crash):
            self.work(controller)
        self.rig.on_tick = None
        return saved["record"]

    def test_a_new_lease_holder_adopts_the_job_a_killed_controller_left_running(self):
        ttl = kubernetes_controller.LEASE_SECONDS
        first = self.leader("controller-a", ttl=ttl)
        self.rig.hold = {"profile"}
        saved = self.crash_at(first, "profile")
        self.left_behind(saved)
        [name] = self.record()["stages"]["profile"]["jobs"]
        self.assertIsNotNone(self.store.get(JOB, NAMESPACE, name))
        second = self.controller("controller-b", ttl=ttl)
        self.assertFalse(second.elect())
        self.store.clock.advance(ttl)
        self.assertTrue(second.elect())
        self.rig.hold = set()
        self.work(second)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"], entry["jobs"]), ("passed", 1, [name]))
        self.assertEqual(self.rig.kinds.count("profile"), 1)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
        self.assertEqual(
            self.store.get(LEASE, NAMESPACE, fleet_resource.CONTROLLER_LEASE)["spec"][
                "holderIdentity"
            ],
            "controller-b",
        )

    def test_a_pass_that_waits_on_a_job_past_the_progress_bound_keeps_the_lease(self):
        ttl = kubernetes_controller.LEASE_SECONDS
        controller = self.leader("controller-a", ttl=ttl)
        self.rig.hold = {"profile"}
        started: list[float] = []

        def wait() -> None:
            controller.renew()
            controller.fence()
            if self.held("profile"):
                started.append(started[0] if started else self.store.clock())
                if self.store.clock() - started[0] > 2 * kubernetes_controller.PROGRESS_SECONDS:
                    self.rig.hold = set()

        self.rig.on_tick = wait
        self.ready(controller)
        self.rig.on_tick = None
        self.assertEqual(self.exits, [])
        self.assertEqual(self.record()["stages"]["profile"]["status"], "passed")

    def test_a_pass_that_shows_no_progress_loses_the_lease_to_the_next_holder(self):
        ttl = kubernetes_controller.LEASE_SECONDS
        first = self.leader("controller-a", ttl=ttl)
        self.rig.hold = {"profile"}
        saved: dict[str, Any] = {}

        def wedge() -> None:
            if not self.held("profile") or saved:
                return
            saved["record"] = (self.directory() / "run.json").read_bytes()
            saved["since"] = self.store.clock()
            for _ in range(int(4 * kubernetes_controller.PROGRESS_SECONDS)):
                self.store.clock.advance(kubernetes_controller.RETRY_SECONDS)
                first.renew()
                try:
                    first.fence()
                except Exited:
                    saved["exited"] = self.store.clock()
                    raise Crash from None

        self.rig.on_tick = wedge
        with self.assertRaises((Crash, kubernetes_controller.LeaseLost)):
            self.work(first)
        self.rig.on_tick = None
        silent = saved["exited"] - saved["since"]
        self.assertGreater(silent, kubernetes_controller.PROGRESS_SECONDS)
        self.assertLessEqual(
            silent,
            kubernetes_controller.PROGRESS_SECONDS
            + kubernetes_controller.RENEW_DEADLINE_SECONDS
            + 2 * kubernetes_controller.RETRY_SECONDS,
        )
        self.assertEqual(self.exits[0], ("controller-a", 1))
        self.left_behind(saved["record"])
        [name] = self.record()["stages"]["profile"]["jobs"]
        second = self.controller("controller-b", ttl=ttl)
        self.assertFalse(second.elect())
        self.store.clock.advance(ttl)
        self.assertTrue(second.elect())
        self.rig.hold = set()
        self.ready(second)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"], entry["jobs"]), ("passed", 1, [name]))
        self.assertEqual(self.rig.kinds.count("profile"), 1)

    def test_a_restarted_controller_adopts_the_job_of_the_uid_its_record_names(self):
        ttl = kubernetes_controller.LEASE_SECONDS
        first = self.leader("controller-a", ttl=ttl)
        self.rig.hold = {"profile"}
        saved = self.crash_at(first, "profile")
        self.left_behind(saved)
        entry = self.record()["stages"]["profile"]
        [name] = entry["jobs"]
        uid = self.store.get(JOB, NAMESPACE, name)["metadata"]["uid"]
        self.assertEqual(entry["job_uids"], {name: uid})
        second = self.controller("controller-b", ttl=ttl)
        second.elect()
        self.store.clock.advance(ttl)
        self.rig.hold = set()
        self.ready(second)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), ("passed", 1))
        self.assertEqual(entry["job_uids"], {name: uid})
        self.assertEqual(self.rig.kinds.count("profile"), 1)
        self.assertIn((name, uid), self.rig.preconditions)

    def test_a_restarted_controller_adopts_every_job_of_a_multi_job_stage(self):
        ttl = kubernetes_controller.LEASE_SECONDS
        first = self.leader("controller-a", ttl=ttl)
        self.rig.hold = {"fabric-probe"}
        saved = self.crash_at(first, "fabric-probe")
        self.left_behind(saved)
        names = self.record()["stages"]["discover"]["jobs"]
        self.assertEqual(len(names), 4)
        second = self.controller("controller-b", ttl=ttl)
        second.elect()
        self.store.clock.advance(ttl)
        self.rig.hold = set()
        self.ready(second)
        self.assertEqual(self.rig.kinds.count("discovery"), 2)
        self.assertEqual(self.rig.kinds.count("fabric-probe"), 2)
        self.assertEqual(self.record()["stages"]["discover"]["jobs"], names)

    def test_an_interrupted_attempt_is_retried_and_adopted_and_never_stalls(self):
        controller = self.leader()
        self.rig.hold = {"profile"}

        def refuse_logs() -> None:
            if self.held("profile") and not self.rig.calls["logs refused"]:
                self.rig.calls["logs refused"] += 1
                self.rig.hold = set()
                self.store.fail(
                    "logs", POD, code=403, message="forbidden", times=kubernetes_target.LOG_TRIES
                )

        self.rig.on_tick = refuse_logs
        controller.elect()
        controller.pump()
        self.assertTrue(controller.work_once())
        self.rig.on_tick = None
        self.assertEqual(self.record()["stages"]["profile"]["status"], "interrupted")
        reconciling = self.condition(fleet_resource.RECONCILING)
        self.assertEqual((reconciling["status"], reconciling["reason"]), ("True", "Retrying"))
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
        self.assertFalse(controller.work_once())
        self.store.clock.advance(1)
        self.work(controller)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), ("passed", 1))
        self.assertEqual(self.rig.kinds.count("profile"), 1)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")

    def test_a_signal_ends_the_process_without_touching_any_job(self):
        since = len(self.rig.requests)
        with (
            patch.object(kubernetes_controller.os, "_exit", side_effect=Exited) as exited,
            self.assertRaises(Exited),
        ):
            kubernetes_controller._exit_now(signal.SIGTERM, None)
        exited.assert_called_once_with(0)
        self.assertEqual(self.rig.requests[since:], [])


class ProgressTests(unittest.TestCase):
    @staticmethod
    def entry(stage: str, instance: str, status: str) -> dict:
        return {
            "stage": stage,
            "instance": instance,
            "status": status,
            "reasons": [],
            "started_at": 1.0,
            "ended_at": 2.0,
        }

    def test_an_engine_stage_counts_every_engine_before_each_starts(self):
        record = {
            "stages": {
                "access": self.entry("access", "", run_record.PASSED),
                "engine-start/engine-1": self.entry("engine-start", "engine-1", "running"),
            }
        }
        found = kubernetes_controller.progress(record, until=None, engines=2)
        self.assertEqual(found.stages["engine-start"], {"passed": 0, "total": 2})
        self.assertEqual(found.stages["access"]["total"], 1)

    def test_a_serving_fleet_keeps_serving_while_router_start_runs_again(self):
        def at(status: str) -> dict:
            entry = self.entry("router-start", "", status)
            if status in (run_record.FAILED, run_record.TIMEOUT):
                entry["failure"] = {"message": "the router-check Job failed"}
            return {"stages": {"router-start": entry}}

        progress = kubernetes_controller.progress
        self.assertTrue(progress(at(run_record.PASSED), until=None, engines=2).serving)
        self.assertFalse(progress(at(run_record.RUNNING), until=None, engines=2).serving)
        rerun = progress(at(run_record.RUNNING), until=None, engines=2, was_serving=True)
        self.assertTrue(rerun.serving)
        for status in (run_record.FAILED, run_record.TIMEOUT):
            with self.subTest(status=status):
                failed = progress(at(status), until=None, engines=2, was_serving=True)
                self.assertFalse(failed.serving)
        stopped = progress(
            at(run_record.RUNNING), until=None, engines=2, stopped=True, was_serving=True
        )
        self.assertFalse(stopped.serving)

    def test_entries_from_before_discover_stopped_the_engines_serve_and_count_nothing(self):
        def record(router: str, started: float) -> dict:
            entries = {
                "router-start": {**self.entry("router-start", "", router), "started_at": started},
                "engine-check/engine-1": {
                    **self.entry("engine-check", "engine-1", run_record.PASSED),
                    "started_at": 30.0,
                },
                "engine-check/engine-2": self.entry("engine-check", "engine-2", run_record.PASSED),
            }
            return {"stages": entries}

        progress = kubernetes_controller.progress
        before = progress(record(run_record.PASSED, 1.0), until=None, engines=2)
        self.assertEqual((before.serving, before.engines), (True, "2/2"))
        down = progress(
            record(run_record.PASSED, 1.0), until=None, engines=2, engines_stopped_at=20.0
        )
        self.assertEqual((down.serving, down.engines), (False, "1/2"))
        running = progress(
            record(run_record.RUNNING, 40.0), until=None, engines=2, engines_stopped_at=20.0
        )
        self.assertFalse(running.serving)
        passed = progress(
            record(run_record.PASSED, 40.0), until=None, engines=2, engines_stopped_at=20.0
        )
        self.assertTrue(passed.serving)
        self.assertEqual(
            kubernetes_controller._without(
                "1/2", record(run_record.PASSED, 1.0), {"engine-2"}, 20.0
            ),
            "1/2",
        )
        self.assertEqual(
            kubernetes_controller._without(
                "1/2", record(run_record.PASSED, 1.0), {"engine-1"}, 20.0
            ),
            "0/2",
        )
