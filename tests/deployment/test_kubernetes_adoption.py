"""Adopting and reviewing the objects of an earlier Kubernetes run."""

import copy
import hashlib
import json
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import cast
from unittest.mock import patch

from narwhal.deployment.capacity import fabric
from narwhal.deployment.kubernetes import cluster as cluster_client
from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.kubernetes import jobs as kubernetes_jobs
from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes import rollout as kubernetes_rollout
from narwhal.deployment.kubernetes import target as kubernetes_target
from narwhal.deployment.pipeline.runner import Stop
from narwhal.deployment.spec import fleet_resource
from narwhal.deployment.spec.hosts import Host
from tests.deployment.kubernetes_cluster import (
    CONFIG_MAP,
    JOB,
    NAMESPACE,
    NODES,
    POD,
    SECRET,
    Rig,
)
from tests.deployment.kubernetes_deploys import (
    ENGINES,
    Crash,
    KubernetesTest,
    call,
    deletions,
    kubernetes_node_kind,
)


class AdoptionTests(KubernetesTest):
    def test_a_job_made_under_the_name_after_a_lost_create_is_not_adopted(self):
        deployment = self.deployment()
        cluster = self.rig.cluster(self.rig.env, self.root / "logs")
        gate = objects.GateJob(
            name="probe",
            kind="fabric-probe",
            command=["ip"],
            deadline_seconds=1,
            keep="deploy/x/jobs/probe",
            node="gpu-a",
        )
        job = kubernetes_rollout.stamp(objects.job(deployment.fleet(), gate), None)
        self.rig.store.fail("create", JOB, name="probe", code=503)
        copies: list[dict] = []
        read = cluster.get

        def get(kind, name):
            found = read(kind, name)
            if kind.kind == "Job" and found is None and not copies:
                copies.append(cluster.create(kind, copy.deepcopy(job)))
            return found

        with patch.object(cluster, "get", get):
            self.assertFalse(deployment.create_job(cluster, job))
        [copied] = copies
        live = self.rig.store.get(JOB, NAMESPACE, "probe")
        self.assertNotEqual(live["metadata"]["uid"], copied["metadata"]["uid"])
        self.assertEqual(deployment.replaced("probe", live), "")
        self.assertNotEqual(deployment.replaced("probe", copied), "")

    def test_a_restart_mid_job_adopts_the_running_job_and_does_not_stall(self):
        self.rig.hold = {"profile"}
        self.crash_when("profile")
        self.crashed()
        entry = self.record()["stages"]["profile"]
        self.assertEqual(entry["status"], "running")
        [name] = entry["jobs"]
        self.assertIsNotNone(self.rig.store.get(JOB, NAMESPACE, name))
        self.rig.hold = set()
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"], entry["jobs"]), ("passed", 1, [name]))
        self.assertEqual(entry["reasons"], ["no attempt yet"])
        self.assertEqual(self.rig.kinds.count("profile"), 1)
        self.assertNotIn("discover", result["data"]["ran"])
        directory = self.run / entry["directory"]
        self.assertTrue((directory / "host" / "profiles.json").is_file())
        self.assertIsNone(self.rig.store._objects[JOB].get((NAMESPACE, name)))

    def test_an_interrupted_attempt_whose_jobs_are_gone_runs_again_and_removes_them(self):
        self.rig.hold = {"profile"}
        self.crash_when("profile")
        self.crashed()
        [name] = self.record()["stages"]["profile"]["jobs"]
        self.rig.store.delete(JOB, NAMESPACE, name, propagation_policy="Background")
        self.rig.settle()
        self.rig.hold = set()
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual(entry["attempt"], 2)
        self.assertEqual(entry["stale_jobs"], [])
        self.assertEqual(self.rig.kinds.count("profile"), 2)
        self.assertIsNone(self.rig.store._objects[CONFIG_MAP].get((NAMESPACE, name)))

    def test_a_job_whose_pod_was_deleted_runs_a_new_attempt_instead_of_resuming(self):
        self.rig.hold = {"profile"}
        lost: dict[str, str] = {}

        def delete_pod() -> None:
            for job in active(self.rig, "profile"):
                if lost:
                    return
                name = job["metadata"]["name"]
                lost["job"] = name
                for pod in self.rig.store.live(POD, NAMESPACE):
                    if (pod["metadata"].get("labels") or {}).get(
                        kubernetes_target.JOB_NAME_LABEL
                    ) == name:
                        self.rig.store.remove(POD, NAMESPACE, pod["metadata"]["name"])
                failed = copy.deepcopy(job)
                failed["status"] = {
                    "failed": 1,
                    "conditions": [
                        {"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}
                    ],
                }
                self.rig.store.put(failed)

        self.rig.on_tick = delete_pod
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), ("interrupted", 1))
        self.assertIn("no pod of it is left to read", entry["failure"]["message"])
        self.assertIsNotNone(self.rig.store.get(JOB, NAMESPACE, lost["job"]))
        self.rig.on_tick = None
        self.rig.hold = set()
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), ("passed", 2))
        self.assertEqual(entry["stale_jobs"], [])
        self.assertNotIn(lost["job"], entry["jobs"])
        self.assertIsNone(self.rig.store._objects[JOB].get((NAMESPACE, lost["job"])))
        self.assertEqual(self.rig.kinds.count("profile"), 2)

    def test_a_gate_clears_its_own_outputs_before_its_tool_refuses_them(self):
        self.assertEqual(self.deploy("run")[0], 0)
        outputs = {
            "profile": ("profiles.json", "profiles.samples.json"),
            "calibrate": ("first-token-calibration.json",),
            "preflight": ("preflight-evidence.json",),
        }
        for kind, names in outputs.items():
            [entry] = self.entries(kind)
            script = " ".join(entry["command"])
            work = entry["keep"].rpartition("/jobs/")[0]
            line = "rm -f -- " + " ".join(f"/narwhal-state/{work}/{name}" for name in names)
            tool = "narwhal-profile" if kind == "profile" else "narwhal-check"
            with self.subTest(kind):
                self.assertIn(line, script)
                self.assertLess(script.index(line), script.index(tool))
        for job in self.rig.jobs.values():
            script = " ".join(job["entry"]["command"])
            for path in re.findall(r"--[a-z-]+-out (/narwhal-state/\S+)", script):
                with self.subTest(job["entry"]["kind"], path=path):
                    self.assertRegex(script, r"rm -f -- [^\n]*" + re.escape(path))

    def test_the_clearing_line_removes_only_the_named_outputs(self):
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work)
        for name in ("profiles.json", "profiles.samples.json", "fleet.json"):
            (work / name).write_text("{}")
        line = kubernetes_jobs.fresh(str(work), "profiles.json", "profiles.samples.json")
        subprocess.run(["sh", "-c", line], check=True)
        self.assertEqual(sorted(path.name for path in work.iterdir()), ["fleet.json"])
        subprocess.run(["sh", "-c", line], check=True)

    def test_every_multi_job_action_replays_safely(self):
        self.rig.hold = {"fabric-probe"}
        self.crash_when("fabric-probe")
        self.crashed()
        names = self.record()["stages"]["discover"]["jobs"]
        self.assertEqual(len(names), 4)
        self.rig.hold = set()
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.rig.kinds[:5], ["key-check", *["discovery", "fabric-probe"] * 2])
        self.assertEqual(self.rig.kinds.count("discovery"), 2)
        self.assertEqual(self.record()["stages"]["discover"]["jobs"], names)
        old = self.rig.pods["engine-2"]
        self.rig.pods["engine-2"] = {**old, "metadata": {**old["metadata"], "uid": "new-uid"}}

        def made() -> list[dict]:
            return [entry for entry in self.rig.created if entry["kind"] == "router-check"]

        checks = len(made())
        self.rig.hold = {"router-check"}
        saved: dict[str, bytes] = {}

        def second_check() -> None:
            started = len(made()) - checks
            if started == 1:
                self.rig.released.add(made()[-1]["name"])
            elif started == 2 and not saved:
                saved["record"] = (self.run / "run.json").read_bytes()
                raise Crash

        self.rig.on_tick = second_check
        with self.assertRaises(Crash):
            self.deploy("run")
        self.left_behind(saved["record"])
        self.rig.on_tick = None
        self.rig.hold = set()
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        replayed = made()[checks:]
        actions = [call(e)[0] for e in replayed]
        self.assertEqual(actions, ["readmit", "responses", "responses"])
        self.assertEqual(replayed[0]["name"], replayed[2]["name"])
        self.assertIn("--completion", call(replayed[2])[1])
        self.assertEqual(self.rig.live_jobs(), [])

    def test_a_signal_leaves_the_running_job_alone(self):
        self.rig.hold = {"profile"}

        def interrupt() -> None:
            if any(
                job["metadata"]["labels"][fleet_resource.GATE_LABEL] == "profile"
                for job in self.rig.live_jobs()
            ):
                raise KeyboardInterrupt

        self.rig.on_tick = interrupt
        code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual(entry["status"], "cancelled")
        [name] = entry["jobs"]
        self.assertIsNotNone(self.rig.store.get(JOB, NAMESPACE, name))
        self.assertNotIn(("Job", name), [(kind, job) for kind, job, _ in deletions(self.rig)])

    def test_a_cancelled_stage_deletes_its_jobs_and_the_pass_stops(self):
        self.rig.hold = {"profile"}
        deployment = self.deployment()
        runner = deployment.runner()
        stop = Stop()

        def cancel() -> None:
            if any(
                job["metadata"]["labels"][fleet_resource.GATE_LABEL] == "profile"
                for job in self.rig.live_jobs()
            ):
                stop.cancel("profile")

        self.rig.on_tick = cancel
        result = runner.run(k8s_inputs.inputs(self.rig.env), stop=stop)
        self.assertTrue(result.stopped)
        entry = self.record()["stages"]["profile"]
        self.assertEqual(entry["status"], "cancelled")
        [name] = entry["jobs"]
        self.assertIn(("Job", name, "Background"), deletions(self.rig))
        self.rig.settle()
        self.assertEqual(self.rig.live_jobs(), [])

    def test_a_cancelled_stage_ends_only_once_its_jobs_pods_are_gone(self):
        self.rig.hold = {"profile"}
        deployment = self.deployment()
        runner = deployment.runner()
        stop = Stop()
        held: dict[str, str] = {}
        waits = []

        def pods(job: str) -> list[dict]:
            return [
                pod
                for pod in self.rig.store.live(POD, NAMESPACE)
                if pod["metadata"]["labels"].get(kubernetes_target.JOB_NAME_LABEL) == job
            ]

        def cancel() -> None:
            if not held:
                for job in active(self.rig, "profile"):
                    for pod in pods(job["metadata"]["name"]):
                        held[job["metadata"]["name"]] = pod["metadata"]["name"]
                        self.rig.store.patch(
                            POD,
                            NAMESPACE,
                            pod["metadata"]["name"],
                            {"metadata": {"finalizers": ["example.com/kubelet"]}},
                        )
                if held:
                    stop.cancel("profile")
                return
            [(job, pod)] = held.items()
            jobs = {item["metadata"]["name"] for item in self.rig.store.live(JOB, NAMESPACE)}
            if job not in jobs and pods(job):
                waits.append(1)
                if len(waits) == 3:
                    self.rig.store.patch(POD, NAMESPACE, pod, {"metadata": {"finalizers": None}})

        self.rig.on_tick = cancel
        result = runner.run(k8s_inputs.inputs(self.rig.env), stop=stop)
        self.assertTrue(result.stopped)
        self.assertEqual(self.record()["stages"]["profile"]["status"], "cancelled")
        [job] = held
        self.assertEqual(len(waits), 3)
        self.assertEqual(pods(job), [])

    def test_a_gate_job_swapped_under_its_name_fails_the_stage_and_is_not_read(self):
        self.rig.hold = {"profile"}
        swapped: dict[str, dict] = {}

        def replace() -> None:
            if not swapped and (running := active(self.rig, "profile")):
                name = running[0]["metadata"]["name"]
                swapped["job"] = swap(self.rig, name)
                self.rig.hold = set()

        self.rig.on_tick = replace
        code, result = self.deploy("run")
        self.rig.on_tick = None
        self.assertEqual(code, 4, result)
        self.assertEqual(result["data"]["failed_stage"], "profile")
        forged = swapped["job"]
        name = forged["metadata"]["name"]
        message = result["errors"][0]["message"]
        self.assertIn(f"Job {name} was replaced", message)
        self.assertIn(forged["metadata"]["uid"], message)
        entry = self.record()["stages"]["profile"]
        self.assertNotEqual(entry["job_uids"][name], forged["metadata"]["uid"])
        directory = self.run / entry["directory"]
        self.assertFalse((directory / "host" / "profiles.json").exists())
        self.assertIsNotNone(self.rig.store.get(JOB, NAMESPACE, name))
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.record()["stages"]["profile"]["attempt"], 2)
        self.assertIsNone(self.rig.store._objects[JOB].get((NAMESPACE, name)))

    def test_a_gate_job_swapped_while_no_runner_ran_is_not_adopted(self):
        self.rig.hold = {"profile"}
        self.crash_when("profile")
        self.crashed()
        entry = self.record()["stages"]["profile"]
        [name] = entry["jobs"]
        created = self.rig.store.get(JOB, NAMESPACE, name)["metadata"]["uid"]
        self.assertEqual(entry["job_uids"], {name: created})
        forged = swap(self.rig, name)
        self.rig.hold = set()
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertEqual(result["data"]["failed_stage"], "profile")
        message = result["errors"][0]["message"]
        self.assertIn(f"Job {name} was replaced", message)
        self.assertIn(forged["metadata"]["uid"], message)
        self.assertEqual(
            self.rig.store.get(JOB, NAMESPACE, name)["metadata"]["uid"], forged["metadata"]["uid"]
        )
        self.assertFalse((self.run / entry["directory"] / "host" / "profiles.json").exists())

    def test_a_gate_reads_only_the_pods_its_job_controller_labelled(self):
        deployment = self.deployment()
        job = {"metadata": {"name": "gate-x", "uid": "uid-x"}}
        owned = {"uid": "uid-x", "controller": True, "kind": "Job"}
        pods = [
            {
                "metadata": {
                    "name": "labelled",
                    "creationTimestamp": "1",
                    "labels": {kubernetes_target.CONTROLLER_UID_LABEL: "uid-x"},
                    "ownerReferences": [owned],
                }
            },
            {
                "metadata": {
                    "name": "named",
                    "creationTimestamp": "2",
                    "labels": {
                        kubernetes_target.JOB_NAME_LABEL: "gate-x",
                        kubernetes_target.CONTROLLER_UID_LABEL: "uid-y",
                    },
                    "ownerReferences": [{**owned, "uid": "uid-y"}],
                }
            },
            {
                "metadata": {
                    "name": "unowned",
                    "creationTimestamp": "3",
                    "labels": {kubernetes_target.CONTROLLER_UID_LABEL: "uid-x"},
                    "ownerReferences": [{**owned, "controller": False}],
                }
            },
        ]
        selectors = []

        class Pods:
            def list(self, kind, labels=None):
                selectors.append(dict(labels or {}))
                return [
                    pod
                    for pod in pods
                    if all(pod["metadata"]["labels"].get(k) == v for k, v in labels.items())
                ]

        found = deployment.job_pods(cast(cluster_client.Cluster, Pods()), job)
        self.assertEqual([pod["metadata"]["name"] for pod in found], ["labelled"])
        self.assertEqual(selectors, [{kubernetes_target.CONTROLLER_UID_LABEL: "uid-x"}])

    def test_a_job_of_the_name_another_owner_controls_is_refused(self):
        uid = self.rig.env[kubernetes_target.FLEET_UID]
        name = objects.job_name("discovery", uid, "discover", "", 1, 0)
        self.rig.store.create(
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": name, "namespace": NAMESPACE},
                "spec": {
                    "template": {
                        "spec": {
                            "restartPolicy": "Never",
                            "containers": [{"name": "gate", "image": "busybox"}],
                        }
                    }
                },
            }
        )
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertEqual(result["data"]["failed_stage"], "discover")
        self.assertIn("another owner controls it", result["errors"][0]["message"])
        deployment = self.deployment()
        with self.assertRaisesRegex(ValueError, "another owner controls it"):
            deployment.adopt({"stage": "discover", "instance": "", "jobs": [name]})


def swap(rig: Rig, name: str) -> dict:
    live = rig.store.get(JOB, NAMESPACE, name)
    forged = copy.deepcopy(live)
    forged.pop("status", None)
    for field in ("uid", "resourceVersion", "creationTimestamp", "managedFields", "generation"):
        forged["metadata"].pop(field, None)
    forged["spec"].pop("selector", None)
    labels = forged["spec"]["template"]["metadata"]["labels"]
    for label in list(labels):
        if "controller-uid" in label:
            del labels[label]
    for pod in rig.store.live(POD, NAMESPACE):
        if (pod["metadata"].get("labels") or {}).get(kubernetes_target.JOB_NAME_LABEL) == name:
            rig.store.remove(POD, NAMESPACE, pod["metadata"]["name"])
    rig.store.remove(JOB, NAMESPACE, name)
    made = rig.store.create(forged)
    assert made["metadata"]["uid"] != live["metadata"]["uid"]
    return made


def active(rig: Rig, kind: str) -> list[dict]:
    return [
        job
        for job in rig.live_jobs()
        if job["metadata"]["labels"][fleet_resource.GATE_LABEL] == kind
        and (job.get("status") or {}).get("active")
    ]


class ReviewTests(KubernetesTest):
    def test_a_new_run_directory_replaces_another_runs_job_of_its_name(self):
        self.rig.hold = {"discovery"}
        self.crash_when("discovery")
        self.crashed()
        first = self.record()["run_id"]
        [held, *_] = self.record()["stages"]["discover"]["jobs"]
        earlier = self.rig.store.get(JOB, NAMESPACE, held)["metadata"]["uid"]
        self.rig.hold = set()
        self.run = self.root / "run-b"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        second = self.record()["run_id"]
        made = [entry for entry in self.rig.created if entry["name"] == held]
        self.assertEqual(len(made), 2)
        self.assertIn(f"deploy/{first}/", made[0]["keep"])
        self.assertIn(f"deploy/{second}/", made[1]["keep"])
        self.assertIn((held, earlier), self.rig.preconditions)
        job = self.rig.jobs[held]["job"]
        self.assertIn(kubernetes_rollout.SPEC_ANNOTATION, job["metadata"]["annotations"])

    def test_every_delete_names_the_uid_it_read(self):
        self.assertEqual(self.deploy("run")[0], 0)
        self.assertTrue(self.rig.preconditions)
        self.assertTrue(all(uid for _, uid in self.rig.preconditions))

    def test_a_brief_api_outage_mid_stage_is_waited_out(self):
        self.rig.hold = {"profile"}
        outage = {}

        def go_down() -> None:
            if not outage and active(self.rig, "profile"):
                outage["at"] = self.rig.store.clock()
                self.rig.outage_until = outage["at"] + 30
                self.rig.hold = set()

        self.rig.on_tick = go_down
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertGreater(self.rig.calls["refused in the outage"], 0)
        self.assertGreaterEqual(self.rig.store.clock(), outage["at"] + 30)
        self.assertEqual(self.rig.kinds.count("profile"), 1)

    def test_an_unreadable_log_interrupts_the_attempt_and_the_next_pass_adopts_the_job(self):
        self.rig.hold = {"profile"}

        def refuse_logs() -> None:
            if active(self.rig, "profile") and not self.rig.calls["logs refused"]:
                self.rig.calls["logs refused"] += 1
                self.rig.hold = set()
                self.rig.store.fail(
                    "logs", POD, code=403, message="forbidden", times=kubernetes_target.LOG_TRIES
                )

        self.rig.on_tick = refuse_logs
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual(entry["status"], "interrupted")
        self.assertIn("its log could not be read", entry["failure"]["message"])
        [name] = entry["jobs"]
        self.assertIsNotNone(self.rig.store.get(JOB, NAMESPACE, name))
        self.rig.on_tick = None
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), ("passed", 1))
        self.assertEqual(self.rig.kinds.count("profile"), 1)

    def test_a_router_pod_that_waits_for_a_node_a_while_still_starts(self):
        label = {"example.com/router": "yes"}
        self.rig.router_selector = label
        waited = {}

        def add_node() -> None:
            pending = self.rig.pods.get("router-0")
            if pending is None:
                return
            waited.setdefault("since", self.rig.store.clock())
            if self.rig.store.clock() - waited["since"] > 60 and "done" not in waited:
                waited["done"] = True
                node = copy.deepcopy(self.rig.store.get(kubernetes_node_kind(), None, "cpu-a"))
                node["metadata"]["labels"].update(label)
                self.rig.store.put(node)

        self.rig.on_tick = add_node
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertTrue(waited.get("done"))

    def test_a_router_pod_no_node_takes_for_minutes_fails_router_start(self):
        self.rig.router_selector = {"example.com/router": "yes"}
        self.assertEqual(self.deploy("run", "--until", "preflight")[0], 0)
        start = self.rig.store.clock()
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertEqual(result["data"]["failed_stage"], "router-start")
        self.assertIn("no node can schedule the pod", result["errors"][0]["message"])
        self.assertGreater(
            self.rig.store.clock() - start, kubernetes_target.ROUTER_UNSCHEDULABLE_SECONDS
        )

    def test_a_key_edited_in_place_reruns_the_engines_and_the_routers(self):
        self.assertEqual(self.deploy("run")[0], 0)
        kept = json.loads((self.run / kubernetes_target.CREDENTIAL_FILE).read_text())
        self.assertEqual(set(kept), {"salt", "hmac", "control_hmac"})
        self.rig.set_key("rotated-in-place-" + "r" * 30)
        code, result = self.deploy("plan")
        self.assertNotIn(
            "engine-prepare[engine-1]", [r["stage"] for r in result["data"]["stages"] if r["runs"]]
        )
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        ran = set(result["data"]["ran"])
        self.assertTrue({f"engine-prepare[{role}]" for role in ENGINES} <= ran)
        self.assertIn("router-start", ran)
        self.assertFalse({"access", "discover"} & ran)
        now = json.loads((self.run / kubernetes_target.CREDENTIAL_FILE).read_text())
        self.assertEqual(now["salt"], kept["salt"])
        self.assertNotEqual(now["hmac"], kept["hmac"])
        stored = (self.run / kubernetes_target.CREDENTIAL_FILE).read_text()
        for key in (SECRET, "rotated-in-place-" + "r" * 30):
            self.assertNotIn(key, stored)
            self.assertNotIn(hashlib.sha256(key.encode()).hexdigest(), stored)
        self.assertEqual(stat.S_IMODE((self.run / "credential.json").stat().st_mode), 0o600)
        code, result = self.deploy("run")
        self.assertEqual(result["data"]["ran"], [])

    def test_a_resumed_sample_whose_server_window_passed_is_interrupted(self):
        self.assertEqual(self.deploy("run")[0], 0)
        hosts = {role: Host(node, "", None, (role,)) for role, node in NODES.items()}
        endpoints = {
            role: fabric.Endpoint(hosts[role], f"10.0.0.{role[-1]}", "f0", "ucx_tcp", None)
            for role in NODES
        }
        engines = {
            role: fabric.Engine(
                role, hosts[role], endpoints[role], "f0", 2, Path("l"), {}, {}, True, False
            )
            for role in NODES
        }
        plan = fabric.Fabric(engines, (), None, 5201, "/tmp", {}, {})  # type: ignore[arg-type]
        sample = fabric.Sample(
            endpoints["engine-1"], endpoints["engine-2"], ("engine-1",), ("engine-2",)
        )
        context = kubernetes_target._LiveContext(self.run)
        first = self.deployment()
        kubernetes_target.JobShell(first, context).sample(plan, "e", sample)  # type: ignore[arg-type]
        server, client = [e["name"] for e in self.rig.created if e["kind"].startswith("fabric-")][
            -2:
        ]
        if self.rig.store._objects[JOB].get((NAMESPACE, client)) is not None:
            self.rig.store.remove(JOB, NAMESPACE, client)
        self.rig.store.put(self.finished(server))
        context.resumed = True  # type: ignore[attr-defined]
        shutil.rmtree(context.directory)
        again = self.deployment()
        with self.assertRaisesRegex(kubernetes_target.Interrupted, "window passed"):
            kubernetes_target.JobShell(again, context).sample(plan, "e", sample)  # type: ignore[arg-type]
        self.rig.settle()
        self.assertIsNone(self.rig.store._objects[JOB].get((NAMESPACE, server)))

    def finished(self, name: str) -> dict:
        job = copy.deepcopy(self.rig.store.get(JOB, NAMESPACE, name))
        job["status"] = {
            "succeeded": 1,
            "conditions": [{"type": "Complete", "status": "True"}],
        }
        return job

    def test_a_pod_waiting_on_its_claim_or_a_passing_runtime_error_is_not_failed(self):
        unbound = {
            "status": {
                "conditions": [
                    {
                        "type": "PodScheduled",
                        "status": "False",
                        "reason": "Unschedulable",
                        "message": "0/3 nodes are available: pod has unbound immediate "
                        "PersistentVolumeClaims.",
                    }
                ]
            }
        }
        self.assertIsNone(kubernetes_jobs.never_runs(unbound, scheduled=True))
        created = {
            "status": {
                "containerStatuses": [
                    {"name": "gate", "state": {"waiting": {"reason": "CreateContainerError"}}}
                ]
            }
        }
        self.assertIsNone(kubernetes_jobs.never_runs(created, scheduled=False))
