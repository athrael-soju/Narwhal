"""Rolling out engines and routers on a Kubernetes fleet."""

import base64
import os
import unittest
from collections.abc import Mapping
from unittest.mock import patch

from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes import rollout as kubernetes_rollout
from narwhal.deployment.kubernetes import target as kubernetes_target
from tests.deployment.kubernetes_cluster import (
    DEPLOYMENT,
    NAMESPACE,
    STATEFUL_SET,
    Rig,
)
from tests.deployment.kubernetes_deploys import ENGINES, KubernetesTest


def lagging(rig: Rig, kind: str, name: str) -> bool:
    workload = rig.store._objects[{"StatefulSet": STATEFUL_SET, "Deployment": DEPLOYMENT}[kind]]
    found = workload.get((NAMESPACE, name))
    if found is None:
        return False
    seen = (found.get("status") or {}).get("observedGeneration", 0)
    return found["metadata"]["generation"] > seen


class RolloutTests(KubernetesTest):
    def setUp(self):
        super().setUp()
        self.mark = 0

    def rerun(self, env: Mapping[str, str]) -> tuple[int, dict]:
        self.rig.store.clock.advance(60)
        self.mark = len(self.rig.created)
        with patch.dict(os.environ, env):
            return self.deploy("run")

    def checked(self) -> bool:
        return any(entry["kind"] == "router-check" for entry in self.rig.created[self.mark :])

    def release_when_seen(self, kind: str, name: str) -> list[bool]:
        self.rig.store.held.add((kind, name))
        released: list[bool] = []

        def release() -> None:
            if (kind, name) in self.rig.store.held and lagging(self.rig, kind, name):
                self.rig.store.held.discard((kind, name))
                released.append(self.checked())

        self.rig.on_tick = release
        self.addCleanup(setattr, self.rig, "on_tick", None)
        return released

    def routers(self) -> dict[str, str]:
        return {name: self.rig.pods[name]["metadata"]["uid"] for name in kubernetes_target.ROUTERS}

    def test_router_start_passes_on_the_router_pods_of_a_new_fleet_file(self):
        self.assertEqual(self.deploy("run")[0], 0)
        old = self.routers()
        released = self.release_when_seen("StatefulSet", objects.ROUTER_SET)
        code, result = self.rerun({"NARWHAL_TTFT_S": "5"})
        self.assertEqual(code, 0, result)
        self.assertIn("router-start", result["data"]["ran"])
        self.assertEqual(released, [False])
        self.rig.settle()
        new = self.routers()
        self.assertFalse(set(old.values()) & set(new.values()))
        recorded = self.record()["stages"]["router-start"]["products"]["router_identity"]
        self.assertEqual({name: value["pod_uid"] for name, value in recorded.items()}, new)
        router = self.rig.store.get(STATEFUL_SET, NAMESPACE, objects.ROUTER_SET)
        revision = router["status"]["updateRevision"]
        self.assertEqual(router["status"]["currentRevision"], revision)
        for name in kubernetes_target.ROUTERS:
            labels = self.rig.pods[name]["metadata"]["labels"]
            self.assertEqual(labels["controller-revision-hash"], revision)

    def test_router_start_waits_for_haproxy_to_roll_out(self):
        released = self.release_when_seen("Deployment", objects.HAPROXY)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(released, [False])

    def test_router_start_waits_for_a_router_of_the_new_pods_to_hold_the_lease(self):
        self.assertEqual(self.deploy("run")[0], 0)
        stale = self.rig.holder
        self.rig.elect = False
        elected: list[bool] = []

        def elect() -> None:
            pods = [self.rig.pods.get(name) for name in kubernetes_target.ROUTERS]
            rolled = all(
                pod is not None
                and pod["metadata"]["uid"] != stale[1]
                and kubernetes_rollout.pod_ready(pod)
                for pod in pods
            )
            if rolled and not self.rig.elect:
                self.rig.elect = True
                elected.append(self.checked())

        self.rig.on_tick = elect
        self.addCleanup(setattr, self.rig, "on_tick", None)
        code, result = self.rerun({"NARWHAL_TTFT_S": "5"})
        self.assertEqual(code, 0, result)
        self.assertEqual(elected, [False])
        self.assertNotEqual(self.rig.holder, stale)

    def test_router_start_fails_while_no_new_router_takes_the_lease(self):
        self.assertEqual(self.deploy("run")[0], 0)
        self.rig.elect = False
        code, result = self.rerun({"NARWHAL_TTFT_S": "5"})
        self.assertEqual(code, 4, result)
        self.assertEqual(result["data"]["failed_stage"], "router-start")
        message = result["errors"][0]["message"]
        self.assertIn("did not roll out", message)
        self.assertIn("took the Lease before pod router-0's router started", message)

    def test_router_start_fails_on_a_haproxy_rollout_past_its_deadline(self):
        self.rig.store.held.add(("Deployment", objects.HAPROXY))

        def stall() -> None:
            haproxy = self.rig.store._objects[DEPLOYMENT].get((NAMESPACE, objects.HAPROXY))
            if haproxy is not None and not haproxy.get("status"):
                stuck = {
                    "type": "Progressing",
                    "status": "False",
                    "reason": kubernetes_rollout.STUCK,
                    "message": 'ReplicaSet "haproxy-1" has timed out progressing.',
                }
                self.rig.store.put({**haproxy, "status": {"conditions": [stuck]}})

        self.rig.on_tick = stall
        self.addCleanup(setattr, self.rig, "on_tick", None)
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertEqual(result["data"]["failed_stage"], "router-start")
        self.assertIn("has timed out progressing", result["errors"][0]["message"])

    def test_engine_start_reads_the_revision_of_the_template_install_applied(self):
        self.assertEqual(self.deploy("run")[0], 0)
        old = {role: self.rig.pods[role]["metadata"]["uid"] for role in ENGINES}
        self.rig.store.create(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "engine-key-v2", "namespace": NAMESPACE},
                "data": {"api-key": base64.b64encode(b"second-" + b"s" * 40).decode()},
            }
        )
        self.rig.secret = {"name": "engine-key-v2", "key": "api-key"}
        released = self.release_when_seen("StatefulSet", "engine")
        code, result = self.rerun({"NARWHAL_KUBERNETES_API_KEY_SECRET": "engine-key-v2/api-key"})
        self.assertEqual(code, 0, result)
        self.assertEqual(len(released), 1)
        self.rig.settle()
        engines = self.rig.store.get(STATEFUL_SET, NAMESPACE, "engine")
        for role in ENGINES:
            pod = self.rig.pods[role]
            self.assertNotEqual(pod["metadata"]["uid"], old[role])
            self.assertEqual(
                pod["metadata"]["labels"]["controller-revision-hash"],
                engines["status"]["updateRevision"],
            )


class RolloutRuleTests(unittest.TestCase):
    def statefulset(self, *, generation=2, seen=2, current="r2", update="r2") -> dict:
        status = {"observedGeneration": seen, "currentRevision": current, "updateRevision": update}
        return {"metadata": {"name": "router", "generation": generation}, "status": status}

    def pod(self, revision="r2", *, ready=True, deleting=False) -> dict:
        metadata: dict = {"labels": {"controller-revision-hash": revision}}
        if deleting:
            metadata["deletionTimestamp"] = "2026-11-29T10:00:00Z"
        condition = {"type": "Ready", "status": "True" if ready else "False"}
        return {"metadata": metadata, "status": {"conditions": [condition]}}

    def test_a_statefulset_has_rolled_out_once_every_pod_is_ready_at_its_update_revision(self):
        rolled = kubernetes_rollout.statefulset_rolled
        pods = {"router-0": self.pod(), "router-1": self.pod()}
        self.assertEqual(rolled(self.statefulset(), pods), "")
        cases = {
            "it does not exist": (None, pods),
            "has not seen generation 3": (self.statefulset(generation=3), pods),
            "rolling its pods to revision r2": (self.statefulset(current="r1"), pods),
            "pod router-1 does not exist": (self.statefulset(), {**pods, "router-1": None}),
            "pod router-1 runs revision r1": (
                self.statefulset(),
                {**pods, "router-1": self.pod("r1")},
            ),
            "pod router-1 is terminating": (
                self.statefulset(),
                {**pods, "router-1": self.pod(deleting=True)},
            ),
            "pod router-1 is not Ready": (
                self.statefulset(),
                {**pods, "router-1": self.pod(ready=False)},
            ),
        }
        for why, (statefulset, found) in cases.items():
            with self.subTest(why):
                self.assertIn(why, rolled(statefulset, found))

    def test_a_deployment_has_rolled_out_once_no_old_or_unavailable_replica_is_left(self):
        def deployment(seen=2, replicas=2, updated=2, available=2, wanted=2):
            status = {
                "observedGeneration": seen,
                "replicas": replicas,
                "updatedReplicas": updated,
                "availableReplicas": available,
            }
            return {
                "metadata": {"name": "haproxy", "generation": 2},
                "spec": {"replicas": wanted},
                "status": status,
            }

        rolled = kubernetes_rollout.deployment_rolled
        self.assertEqual(rolled(deployment()), "")
        cases = {
            "has not seen generation 2": deployment(seen=1),
            "1 of 2 pods run its current template": deployment(updated=1, replicas=3),
            "1 old pods are still running": deployment(replicas=3),
            "1 of 2 updated pods are available": deployment(available=1),
        }
        for why, found in cases.items():
            with self.subTest(why):
                self.assertIn(why, rolled(found))

    def test_the_lease_holder_must_have_taken_the_lease_in_a_current_router_container(self):
        routers = {"router-0": {"started_at": "2026-11-29T10:00:05Z"}, "router-1": {}}

        def lease(holder, acquired="2026-11-29T10:00:06.250000Z"):
            return {"spec": {"holderIdentity": holder, "acquireTime": acquired}}

        holder = kubernetes_rollout.lease_holder
        self.assertEqual(holder(lease("router-0:4f2a"), routers), "")
        self.assertEqual(holder(lease("router-0:4f2a", "2026-11-29T10:00:05.500000Z"), routers), "")
        cases = {
            "does not exist": None,
            "names no holder": lease(""),
            "is no router pod": lease("router-2:4f2a"),
            "before pod router-0's router started": lease(
                "router-0:4f2a", "2026-11-29T10:00:04.999999Z"
            ),
            "before pod router-1's router started": lease("router-1:77c1"),
        }
        for why, found in cases.items():
            with self.subTest(why):
                self.assertIn(why, holder(found, routers))

    def test_a_router_id_with_a_colon_names_its_router(self):
        routers = {"router-0:8000": {"started_at": "2026-11-29T10:00:05Z"}}
        lease = {
            "spec": {
                "holderIdentity": "router-0:8000:4f2a",
                "acquireTime": "2026-11-29T10:00:06Z",
            }
        }
        self.assertEqual(kubernetes_rollout.lease_holder(lease, routers), "")
