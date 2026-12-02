"""How the fleet controller applies edits to a NarwhalFleet, stops it and replays it."""

import copy
import json
import os
from unittest.mock import patch

from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes.controller import log, publish
from narwhal.deployment.kubernetes.controller import runs as controller_runs
from narwhal.deployment.kubernetes.controller.controller import Controller
from narwhal.deployment.kubernetes.target import deployment as kubernetes_target
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from tests.deployment.controllers import DERIVED, JOBS, TTL, ControllerTest
from tests.deployment.kubernetes_cluster import (
    CONFIG_MAP,
    JOB,
    LEASE,
    NAMESPACE,
    PERSISTENT_VOLUME_CLAIM,
    POD,
    STATEFUL_SET,
    ApiError,
    Exit,
)
from tools.maintenance import fake_cluster


class EditTests(ControllerTest):
    def test_an_edit_that_reruns_the_running_stage_cancels_it(self):
        controller = self.leader()
        self.rig.hold = {"profile"}
        profiles: list[str] = []

        def edit() -> None:
            running = [
                job["metadata"]["name"]
                for job in self.rig.live_jobs()
                if job["metadata"]["labels"][fleet_resource.GATE_LABEL] == "profile"
                and (job.get("status") or {}).get("active")
            ]
            for name in running:
                if name not in profiles:
                    profiles.append(name)
                    if len(profiles) == 1:
                        self.edit({"profiling": {"warmupRequests": 9}})
                        controller.pump()
                    else:
                        self.rig.released.add(name)

        self.rig.on_tick = edit
        self.work(controller)
        self.rig.on_tick = None
        self.assertEqual(len(profiles), 2)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), ("passed", 2))
        deletes = [d for d in self.store.deletes if d.kind == "Job" and d.name == profiles[0]]
        self.assertTrue(deletes)
        self.assertTrue(all(d.propagation == "Background" for d in deletes))
        self.assertEqual(self.status()["observedGeneration"], 2)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")

    def test_an_edit_that_does_not_rerun_the_running_stage_waits_for_its_instance(self):
        controller = self.leader()
        self.rig.hold = {"profile"}
        seen: dict[str, list[str]] = {}

        def edit() -> None:
            if self.held("profile") and not seen:
                seen["before"] = list(self.rig.kinds)
                self.edit({"slo": {"ttftS": "5"}})
                self.rig.hold = set()
                controller.pump()

        self.rig.on_tick = edit
        controller.elect()
        controller.pump()
        self.assertTrue(controller.work_once())
        self.rig.on_tick = None
        record = self.record()
        self.assertEqual(record["stages"]["profile"]["status"], "passed")
        self.assertNotIn("calibrate", record["stages"])
        self.assertEqual(self.condition(fleet_resource.RECONCILING)["status"], "True")
        self.work(controller)
        self.assertEqual(self.rig.kinds.count("profile"), 1)
        self.assertEqual(self.record()["stages"]["profile"]["attempt"], 1)
        self.assertEqual(self.status()["observedGeneration"], 2)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")

    def test_an_edit_just_before_the_pass_starts_still_stops_it(self):
        controller = self.leader()
        checks = controller.reconciler._blocked
        edited = []

        def blocked(fleet):
            if not edited:
                edited.append(True)
                self.edit({"profiling": {"warmupRequests": 9}})
                controller.pump()
            return checks(fleet)

        with patch.object(controller.reconciler, "_blocked", blocked):
            self.assertEqual(self.work(controller), 2)
        self.assertEqual(self.rig.kinds.count("profile"), 1)
        self.assertEqual(self.record()["stages"]["profile"]["attempt"], 1)
        self.assertEqual(self.status()["observedGeneration"], 2)

    def test_an_edit_whose_interrupt_fails_is_heard_again(self):
        controller = self.leader()
        self.rig.hold = {"profile"}
        profiles: list[str] = []
        interrupt = controller.interrupt
        failures = []

        def failing(running, fleet):
            if not failures:
                failures.append(True)
                raise RuntimeError("the interrupt failed")
            interrupt(running, fleet)

        def edit() -> None:
            for job in self.rig.live_jobs():
                name = job["metadata"]["name"]
                if job["metadata"]["labels"][fleet_resource.GATE_LABEL] != "profile":
                    continue
                if not (job.get("status") or {}).get("active") or name in profiles:
                    continue
                profiles.append(name)
                if len(profiles) == 1:
                    self.edit({"profiling": {"warmupRequests": 9}})
                    with (
                        patch.object(controller, "_interrupt", failing),
                        self.assertRaises(RuntimeError),
                    ):
                        controller.pump()
                    controller.pump()
                else:
                    self.rig.released.add(name)

        self.rig.on_tick = edit
        self.work(controller)
        self.rig.on_tick = None
        self.assertEqual(len(profiles), 2)
        self.assertEqual(self.record()["stages"]["profile"]["attempt"], 2)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")

    def test_a_relist_that_finds_the_fleet_made_again_ends_the_old_pass(self):
        controller = self.leader()
        self.rig.hold = {"profile"}
        old_uid = self.fleet()["metadata"]["uid"]
        old = self.directory()
        made: list[dict] = []

        def recreate() -> None:
            if self.held("profile") and not made:
                self.store.delete(
                    self.fleet_kind, NAMESPACE, fleet_resource.NAME, propagation_policy="Background"
                )
                fresh = copy.deepcopy(self.rig.fleet)
                for field in ("uid", "resourceVersion", "creationTimestamp", "generation"):
                    fresh["metadata"].pop(field, None)
                fresh["metadata"].pop("managedFields", None)
                fresh.pop("status", None)
                made.append(self.store.create(fresh, field_manager="helm"))
                self.store.compact()
                controller.pump()
                self.rig.hold = set()

        self.rig.on_tick = recreate
        controller.elect()
        controller.pump()
        self.assertTrue(controller.work_once())
        self.rig.on_tick = None
        self.assertEqual(
            json.loads((old / "run.json").read_text())["stages"]["profile"]["status"], "cancelled"
        )
        for state in (controller.written, controller.ready, controller.previous):
            self.assertNotIn(old_uid, state)
        self.rig.fleet = made[0]
        self.work(controller)
        self.assertNotEqual(self.directory(), old)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())

    def made_again(self) -> tuple[Controller, str, dict, int]:
        controller = self.ready()
        old_uid = self.fleet()["metadata"]["uid"]
        old = json.loads((self.directory() / "run.json").read_text())
        self.store.delete(
            self.fleet_kind, NAMESPACE, fleet_resource.NAME, propagation_policy="Background"
        )
        fresh = copy.deepcopy(self.rig.fleet)
        for field in ("uid", "resourceVersion", "creationTimestamp", "generation"):
            fresh["metadata"].pop(field, None)
        fresh["metadata"].pop("managedFields", None)
        fresh.pop("status", None)
        fresh["spec"]["reuseFrom"] = old_uid
        self.rig.fleet = self.store.create(fresh, field_manager="helm")
        jobs = len(self.rig.kinds)
        self.work(controller)
        return controller, old_uid, old, jobs

    def reused_files(self) -> dict[str, bytes]:
        found = {}
        for stage in ("profile", "calibrate"):
            attempt = self.directory() / self.record()["stages"][stage]["directory"]
            for path in sorted(attempt.rglob("*")):
                if path.is_file():
                    found[str(path.relative_to(self.directory()))] = path.read_bytes()
        return found

    def test_a_fleet_made_again_reuses_the_profiles_and_calibration_it_names(self):
        _, old_uid, old, jobs = self.made_again()
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())
        ran = self.rig.kinds[jobs:]
        self.assertNotIn("profile", ran)
        self.assertNotIn("calibrate", ran)
        self.assertIn("preflight", ran)
        record = self.record()
        for stage in ("profile", "calibrate"):
            self.assertEqual(record["stages"][stage]["reused"]["run_id"], old["run_id"])
            condition = self.condition(fleet_resource.stage_condition(stage))
            self.assertEqual((condition["status"], condition["reason"]), ("True", "Reused"))
            self.assertIn(f"evidence reused from run {old['run_id']}", condition["message"])
        self.assertEqual(
            self.condition(fleet_resource.stage_condition("preflight"))["reason"], "Passed"
        )
        self.assertIn(old_uid, self.status()["previousRuns"])
        self.assertIn("attest-capture", {e["stage"] for e in record["stages"].values()})
        self.assertIsNone(record["stages"]["attest-capture[engine-1]"]["reused"])

    def test_fleet_limits_copies_reused_evidence_from_the_new_runs_work_directories(self):
        _, _, old, jobs = self.made_again()
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())
        self.assertIn("state", self.rig.kinds[jobs:])
        record = self.record()
        self.assertNotEqual(record["run_id"], old["run_id"])
        work = self.state / "deploy" / record["run_id"]
        for stage, names in (
            ("profile", ("profiles.json", "profiles.samples.json")),
            ("calibrate", ("first-token-calibration.json",)),
        ):
            attempt = record["stages"][stage]["directory"]
            for name in names:
                copied = self.directory() / attempt / "host" / name
                self.assertEqual((work / attempt / name).read_bytes(), copied.read_bytes())
        limits = record["stages"]["fleet-limits"]["directory"]
        fleet = (self.directory() / limits / "fleet.json").read_text()
        self.assertNotIn(old["run_id"], fleet)
        self.assertIn(f"/deploy/{record['run_id']}/{limits}/profiles.json", fleet)

    def test_a_gate_that_failed_in_a_tool_names_its_error_in_the_stage_condition(self):
        missing = "/narwhal-state/deploy/run/stages/calibrate/attempt-1/first-token.json"
        self.rig.outcomes["state"] = Exit(
            1,
            f"cp: cannot stat '{missing}': No such file or directory\n"
            "narwhal-gate: sh exited with status 1\n",
        )
        self.work(self.leader())
        condition = self.condition(fleet_resource.stage_condition("fleet-limits"))
        self.assertEqual(condition["reason"], "Failed")
        self.assertIn(
            f"cp: cannot stat '{missing}': No such file or directory (sh exited with status 1)",
            condition["message"],
        )

    def test_reused_evidence_is_never_cleared_as_partial_output(self):
        controller, _, old, _ = self.made_again()
        copied = self.reused_files()
        self.assertTrue(copied)
        self.edit({"slo": {"ttftS": "5"}})
        jobs = len(self.rig.kinds)
        self.work(controller)
        self.assertIn("preflight", self.rig.kinds[jobs:])
        self.assertEqual(self.reused_files(), copied)
        record = run_record.read(self.directory())
        first = record["stages"]["profile"]["directory"]
        record["stages"]["profile"].update(
            status=run_record.RUNNING, ended_at=None, outputs=[], products={}, reused=None
        )
        run_record.write(self.directory(), record)
        self.edit({"slo": {"ttftS": "6"}})
        jobs = len(self.rig.kinds)
        self.work(controller)
        self.assertNotIn("profile", self.rig.kinds[jobs:])
        self.assertIn("state", self.rig.kinds[jobs:])
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), (run_record.PASSED, 2))
        work = self.state / "deploy" / self.record()["run_id"] / entry["directory"]
        self.assertTrue((work / "profiles.json").is_file())
        self.assertEqual(entry["reused"]["run_id"], old["run_id"])
        kept = {name: data for name, data in copied.items() if name.startswith(first + "/")}
        self.assertTrue(kept)
        for name, data in kept.items():
            self.assertEqual((self.directory() / name).read_bytes(), data, name)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())

    def test_a_reuse_source_is_kept_by_pruning(self):
        parent = self.state / "runs" / NAMESPACE
        parent.mkdir(parents=True, mode=0o700)
        old = [f"0000000{n}-0000-4000-8000-000000000000" for n in range(3)]
        for age, uid in enumerate(old):
            (parent / uid).mkdir(mode=0o700)
            os.utime(parent / uid, (1000 + age, 1000 + age))
        current = self.fleet()["metadata"]["uid"]
        kept = controller_runs.prune_runs(self.state, NAMESPACE, current, 2, old[0])
        self.assertEqual(kept, [old[2]])
        self.assertEqual(sorted(path.name for path in parent.iterdir()), sorted([old[0], old[2]]))

    def test_pruning_a_run_directory_deletes_its_work_tree(self):
        self.ready()
        current = self.fleet()["metadata"]["uid"]
        run_id = self.record()["run_id"]
        text = (self.directory() / run_record.RECORD).read_text()
        parent = self.state / "runs" / NAMESPACE
        old = [f"0000000{n}-0000-4000-8000-000000000000" for n in range(3)]
        runs = [f"{n + 1:032x}" for n in range(3)]
        trees = self.state / "deploy"
        for age, (uid, run) in enumerate(zip(old, runs, strict=True)):
            (parent / uid).mkdir(mode=0o700)
            (parent / uid / run_record.RECORD).write_text(text.replace(run_id, run))
            os.utime(parent / uid, (1000 + age, 1000 + age))
            (trees / run / "stages" / "profile").mkdir(parents=True)
            (trees / run / "stages" / "profile" / "profiles.json").write_text("{}")
        (parent / "00000009-0000-4000-8000-000000000000").mkdir(mode=0o700)
        os.utime(parent / "00000009-0000-4000-8000-000000000000", (900, 900))
        kept = controller_runs.prune_runs(self.state, NAMESPACE, current, 2, old[0])
        self.assertEqual(kept, [old[2]])
        self.assertEqual(
            sorted(path.name for path in trees.iterdir()), sorted([run_id, runs[0], runs[2]])
        )

    def test_an_expired_watch_lists_again_and_sees_the_edit(self):
        controller = self.ready()
        self.edit({"slo": {"ttftS": "5"}})
        self.store.compact()
        jobs = len(self.rig.kinds)
        with patch.object(
            controller.informer, "_relist", wraps=controller.informer._relist
        ) as relist:
            self.work(controller)
        self.assertTrue(relist.called)
        self.assertEqual(self.status()["observedGeneration"], 2)
        self.assertIn("preflight", self.rig.kinds[jobs:])
        self.assertNotIn("profile", self.rig.kinds[jobs:])
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")


class PinnedTreeTests(ControllerTest):
    def test_status_reports_the_tree_and_the_engines_discover_pinned(self):
        self.edit(
            {
                "until": "discover",
                "engines": {
                    "nodes": None,
                    "ports": None,
                    "fabricInterface": "fabric0",
                    "nodeCount": 2,
                    "model": {"treeSha256": None},
                },
            }
        )
        self.ready()
        self.assertEqual(self.status()["model"], {"treeSha256": fake_cluster.TREE})
        self.assertEqual(self.status()["engines"], "0/4")
        self.edit({"engines": {"model": {"treeSha256": fake_cluster.TREE}}})
        self.work(self.leader("controller-b"))
        self.assertNotIn("model", self.status())


class StopTests(ControllerTest):
    def router_claims(self) -> None:
        for pod in objects.ROUTER_PODS:
            self.store.create(
                {
                    "apiVersion": "v1",
                    "kind": "PersistentVolumeClaim",
                    "metadata": {"name": f"{objects.ROUTER_VOLUME}-{pod}", "namespace": NAMESPACE},
                    "spec": {"accessModes": ["ReadWriteOnce"]},
                }
            )

    def claims(self) -> list[str]:
        return sorted(
            c["metadata"]["name"] for c in self.store.live(PERSISTENT_VOLUME_CLAIM, NAMESPACE)
        )

    def test_stopped_deletes_the_workloads_in_order_and_keeps_the_state(self):
        controller = self.ready()
        self.router_claims()
        since = len(self.store.deletes)
        self.edit({"stopped": True})
        self.work(controller)
        stopped = self.condition(fleet_resource.STOPPED)
        self.assertEqual((stopped["status"], stopped["reason"]), ("True", "Stopped"))
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "False")
        self.assertEqual(self.condition(fleet_resource.RECONCILING)["status"], "False")
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
        self.assertFalse(self.status()["serving"])
        self.assertEqual(self.status()["engines"], "0/2")
        self.rig.settle()
        self.assertEqual(self.derived(), [])
        deletes = self.store.deletes[since:]
        self.assertTrue(all(d.propagation == "Background" for d in deletes))
        order = [(d.kind, d.name) for d in deletes]
        self.assertLess(
            order.index(("StatefulSet", "router")), order.index(("Deployment", "haproxy"))
        )
        self.assertLess(
            order.index(("Deployment", "haproxy")), order.index(("StatefulSet", "engine"))
        )
        self.assertEqual(self.claims(), ["router-state-router-0", "router-state-router-1"])
        self.assertTrue((self.directory() / "run.json").is_file())
        jobs = len(self.rig.kinds)
        self.edit({"stopped": False})
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())
        self.assertEqual(self.condition(fleet_resource.STOPPED)["status"], "False")
        self.assertTrue(self.status()["serving"])
        self.assertNotIn("discovery", self.rig.kinds[jobs:])
        self.assertEqual(self.record()["stages"]["engine-start[engine-1]"]["attempt"], 2)

    def test_a_stopped_fleet_reads_stopped_and_names_the_stage_its_last_pass_reached(self):
        self.rig.fail_kind = "preflight"
        controller = self.leader()
        with self.assertLogs(log.log, "WARNING"):
            self.work(controller)
        self.assertEqual(self.status()["stage"], "preflight")
        self.edit({"stopped": True})
        self.work(controller)
        self.assertEqual(self.status()["stage"], publish.STOPPED_STAGE)
        stopped = self.condition(fleet_resource.STOPPED)
        self.assertEqual((stopped["status"], stopped["reason"]), ("True", "Stopped"))
        self.assertTrue(stopped["message"].endswith("; the last pass reached preflight"), stopped)

    def test_an_unstopped_fleet_does_not_serve_until_its_routers_start_again(self):
        controller = self.ready()
        self.edit({"stopped": True})
        self.work(controller)
        self.assertFalse(self.status()["serving"])
        record = self.record()
        for stage in kubernetes_target.STOP_INVALIDATES:
            statuses = {e["status"] for e in record["stages"].values() if e["stage"] == stage}
            self.assertEqual(statuses, {"invalidated"}, stage)
        self.rig.hold = {"engine-check"}
        seen: list[tuple[bool, set[str]]] = []

        def look() -> None:
            if self.held("engine-check") and not seen:
                routers = {
                    o["metadata"]["name"] for o in self.derived() if o["kind"] == "StatefulSet"
                }
                seen.append((self.status().get("serving"), routers))
                self.rig.released.update(j["metadata"]["name"] for j in self.rig.live_jobs())
                self.rig.hold = set()

        self.rig.on_tick = look
        self.edit({"stopped": False})
        self.work(controller)
        self.rig.on_tick = None
        [(serving, sets)] = seen
        self.assertNotIn("router", sets)
        self.assertFalse(serving)
        self.assertTrue(self.status()["serving"])

    def test_stopped_during_a_stage_cancels_it(self):
        controller = self.leader()
        self.rig.hold = {"profile"}
        stopped = []

        def stop() -> None:
            if self.held("profile") and not stopped:
                stopped.append(True)
                self.edit({"stopped": True})
                controller.pump()

        self.rig.on_tick = stop
        self.work(controller)
        self.rig.on_tick = None
        self.assertEqual(self.record()["stages"]["profile"]["status"], "cancelled")
        self.assertEqual(self.condition(fleet_resource.STOPPED)["status"], "True")
        self.rig.settle()
        self.assertEqual(self.derived(), [])

    def test_deleting_the_fleet_mid_stage_leaves_cleanup_to_the_garbage_collector(self):
        controller = self.leader()
        self.router_claims()
        self.rig.hold = {"profile"}
        deleted: list[int] = []
        directory = self.directory()

        def delete() -> None:
            if self.held("profile") and not deleted:
                deleted.append(len(self.rig.requests))
                self.store.delete(
                    self.fleet_kind, NAMESPACE, fleet_resource.NAME, propagation_policy="Background"
                )
                controller.pump()

        self.rig.on_tick = delete
        self.work(controller)
        self.rig.on_tick = None
        self.rig.settle()
        with self.assertRaises(ApiError) as missing:
            self.fleet()
        self.assertEqual(missing.exception.code, 404)
        owner = objects.Owner.of(self.rig.fleet)
        found = [obj for kind in (*DERIVED, POD) for obj in self.store.live(kind, NAMESPACE)]
        self.assertEqual([o for o in found if objects.controlled(owner, o)], [])
        self.assertEqual([o["metadata"]["name"] for o in self.store.live(POD, NAMESPACE)], [])
        after = self.writes(deleted[0])
        self.assertNotIn(("patch", fleet_resource.GROUP, f"{fleet_resource.PLURAL}/status"), after)
        self.assertTrue((directory / "run.json").is_file())
        self.assertEqual(self.claims(), ["router-state-router-0", "router-state-router-1"])
        self.assertFalse(controller.work_once())


class ReplayTests(ControllerTest):
    def test_every_write_whose_reply_is_lost_is_replayed_safely(self):
        faults = [
            ("create", lambda: JOB, None),
            ("apply", lambda: STATEFUL_SET, None),
            ("apply", lambda: CONFIG_MAP, None),
            ("patch", lambda: POD, None),
            ("delete", lambda: JOB, None),
            ("patch", lambda: self.fleet_kind, fleet_resource.NAME),
            ("create", lambda: LEASE, None),
            ("replace", lambda: LEASE, None),
        ]
        for verb, kind, name in faults:
            with self.subTest(verb=verb, kind=kind().kind):
                self.doCleanups()
                self.setUp()
                controller = self.controller()
                self.store.fail(verb, kind(), name=name, code=504, commit=True)
                controller.elect()
                for _ in range(2):
                    self.store.clock.advance(TTL / 2)
                    controller.elect()
                self.work(controller)
                self.assertFalse(
                    [f for f in self.store.faults if f.verb == verb], "the fault never fired"
                )
                self.assertEqual(self.rig.kinds, JOBS)
                self.assertEqual(
                    self.condition(fleet_resource.READY).get("status"), "True", self.status()
                )
                leases = sorted(
                    lease["metadata"]["name"] for lease in self.store.live(LEASE, NAMESPACE)
                )
                self.assertEqual(
                    leases, sorted([fleet_resource.CONTROLLER_LEASE, objects.ROUTER_LEASE])
                )
