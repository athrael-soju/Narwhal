"""The credentials, control token and RBAC a Kubernetes deployment hands its pods."""

import base64
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import narwhal
from narwhal.deployment.kubernetes import cluster as cluster_client
from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes import rollout as kubernetes_rollout
from narwhal.deployment.kubernetes.target import credentials, routers
from narwhal.deployment.kubernetes.target import deployment as kubernetes_target
from narwhal.deployment.launch_engine import kubernetes as launch_kubernetes
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.runtime.control_token import ROUTER_TOKEN_ENV
from tests.deployment.fleet_objects import unpacked
from tests.deployment.kubernetes_cluster import (
    CONFIG_MAP,
    CONTROL_SECRET,
    NAMESPACE,
    NARWHAL_IMAGE,
    SECRET,
    SECRET_KEY,
    SECRET_NAME,
    unpack,
)
from tests.deployment.kubernetes_deploys import DERIVED, ENGINES, KubernetesTest


class CredentialTests(KubernetesTest):
    def test_no_object_log_or_run_file_holds_the_key(self):
        self.assertEqual(self.deploy("run")[0], 0)
        secret = SECRET.encode()
        for path in self.run.rglob("*"):
            if path.is_file():
                with self.subTest(path=str(path.relative_to(self.run))):
                    self.assertNotIn(secret, path.read_bytes())
        for kind in DERIVED:
            for obj in self.rig.store.live(kind, NAMESPACE):
                self.assertNotIn(SECRET, json.dumps(obj))
        for job in self.rig.jobs.values():
            for data in self.rig.files(job["entry"]).values():
                self.assertNotIn(secret, data, job["entry"]["name"])
            self.assertNotIn(SECRET, json.dumps(job["job"]))
        for logs in self.rig.store._logs.values():
            self.assertNotIn(SECRET, logs)

    def test_only_the_jobs_that_call_engines_hold_the_key(self):
        self.assertEqual(self.deploy("run")[0], 0)
        keyed = {
            entry["kind"]
            for job in self.rig.jobs.values()
            for entry in (job["entry"],)
            if "NARWHAL_ENGINE_KEY" in entry["env"]
        }
        self.assertEqual(
            keyed,
            {
                "key-check",
                "engine-check",
                "pod-evidence",
                "sidecar-verify",
                "finalize-fleet",
                "profile",
                "calibrate",
                "preflight",
            },
        )
        for job in self.rig.jobs.values():
            for item in job["entry"]["env"].values():
                self.assertNotIn("value", item if "valueFrom" in item else {})
        for entry in self.entries("prepare"):
            role = unpack(self.rig.inputs[entry["name"]])[".env"]
            self.assertIn(b"NARWHAL_KUBERNETES_API_KEY_SECRET=engine-key-v1/api-key", role)
            self.assertNotIn(b"NARWHAL_ENGINE_API_KEY", role)
            self.assertNotIn(b"NARWHAL_ENGINE_KEY", role)

    def test_every_job_mounts_only_the_state_directories_its_command_names(self):
        self.assertEqual(self.deploy("run")[0], 0)
        outside = set()
        for name, job in self.rig.jobs.items():
            spec = job["job"]["spec"]["template"]["spec"]
            [container] = spec["containers"]
            if job["entry"]["kind"] != "discovery" and not job["entry"]["kind"].startswith(
                "fabric"
            ):
                self.assertEqual(container["image"], NARWHAL_IMAGE, name)
            mounts = {
                m["mountPath"]: m for m in container["volumeMounts"] if m["name"] == "narwhal-state"
            }
            keep = mounts.pop("/narwhal-keep")["subPath"]
            work = keep.rpartition("/jobs/")[0]
            named = set(
                re.findall(r"/narwhal-state/[A-Za-z0-9._/-]+", " ".join(container["command"]))
            )
            with self.subTest(name, kind=job["entry"]["kind"]):
                for path, mount in mounts.items():
                    self.assertEqual(path, f"/narwhal-state/{mount['subPath']}")
                    self.assertRegex(mount["subPath"], r"^deploy/[^/]")
                    if not mount.get("readOnly") and mount["subPath"] != work:
                        outside.add(job["entry"]["kind"])
                for path in named:
                    self.assertTrue(
                        any(path == m or path.startswith(m + "/") for m in mounts), path
                    )
        self.assertEqual(outside, set())
        for kind in ("engine-check", "pod-evidence", "sidecar-verify"):
            for entry in self.entries(kind):
                [job] = [j for j in self.rig.jobs.values() if j["entry"] is entry]
                [container] = job["job"]["spec"]["template"]["spec"]["containers"]
                mounts = [m for m in container["volumeMounts"] if m["name"] == "narwhal-state"]
                self.assertEqual([m["mountPath"] for m in mounts], ["/narwhal-keep"], kind)
        [router] = [w for w in self.rig.workloads if w["metadata"]["name"] == "router"]
        spec = router["spec"]["template"]["spec"]
        self.assertEqual([v for v in spec["volumes"] if "persistentVolumeClaim" in v], [])
        [container] = spec["containers"]
        self.assertEqual([m for m in container["volumeMounts"] if m["name"] == "narwhal-state"], [])
        [files] = [m for m in container["volumeMounts"] if m["name"] == objects.ROUTER_FLEET_VOLUME]
        fleet = container["command"][container["command"].index("--fleet") + 1]
        self.assertEqual(files["mountPath"], fleet.rpartition("/")[0])
        self.assertIs(files["readOnly"], True)
        [packed] = [v for v in spec["volumes"] if v["name"] == objects.ROUTER_PACKED_VOLUME]
        held = [
            self.rig.store.get(CONFIG_MAP, NAMESPACE, source["configMap"]["name"])
            for source in packed["projected"]["sources"]
        ]
        limits = self.run / self.record()["stages"]["fleet-limits"]["directory"]
        self.assertEqual(
            unpacked(held),
            {name: (limits / name).read_bytes() for name in routers.ROUTER_FILES},
        )
        self.assertEqual(container["image"], NARWHAL_IMAGE)

    def test_no_fleet_chooses_the_image_that_runs_narwhal_code(self):
        other = "registry.example/narwhal@sha256:" + "9" * 64
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["images"]["narwhal"] = other
        fleet["spec"]["engines"]["launch"] = [
            *fleet["spec"]["engines"].get("launch", []),
            {"name": kubernetes_target.SIDECAR_IMAGE_ENV, "value": other},
        ]
        with self.assertRaisesRegex(ValueError, kubernetes_target.SIDECAR_IMAGE_ENV):
            kubernetes_rollout.settings_env(fleet, self.rig.settings)
        del fleet["spec"]["engines"]["launch"][-1]
        env = kubernetes_rollout.settings_env(fleet, self.rig.settings)
        self.assertEqual(env[kubernetes_target.SIDECAR_IMAGE_ENV], NARWHAL_IMAGE)

    def test_a_weak_key_in_the_named_secret_is_refused_before_any_stage(self):
        self.rig.set_key("short-key")
        code, result = self.deploy("run")
        self.assertEqual(code, 2, result)
        message = json.dumps(result)
        self.assertIn(
            f"the key {SECRET_KEY} of the Secret {SECRET_NAME} holds fewer than 32 random bytes",
            message,
        )
        self.assertNotIn("short-key", message)
        self.assertEqual(self.rig.kinds, ["key-check"])
        self.rig.set_key("ab" * 32)
        self.assertEqual(self.deploy("run")[0], 0)

    def test_the_key_check_reports_a_weak_key_by_the_rule_plan_applies_on_ssh_hosts(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "salt").write_text("00" * 32)
        script = credentials._KEY_HMAC.replace(
            "/tmp/narwhal-in/salt", str(folder / "salt")
        ).replace("/tmp/narwhal-key.json", str(folder / "key.json"))
        source = str(Path(narwhal.__file__).resolve().parents[1])
        for key, weak in (("ab" * 32, False), ("x" * 43, False), ("ab" * 31, True), ("", True)):
            with self.subTest(key=key):
                subprocess.run(
                    [sys.executable, "-c", script],
                    env={"PYTHONPATH": source, launch_kubernetes.API_KEY_ENV: key},
                    check=True,
                )
                reported = json.loads((folder / "key.json").read_text())
                self.assertIs(reported[credentials.ENGINE_KEY_WEAK], weak)
                self.assertNotIn(key or "-", json.dumps(reported))

    def test_an_environment_that_holds_the_key_is_refused(self):
        with patch.dict(os.environ, {"NARWHAL_ENGINE_KEY": SECRET}):
            code, result = self.deploy("plan")
        self.assertEqual(code, 2, result)
        self.assertTrue(
            any("holds the engine API key" in e["message"] for e in result["errors"]), result
        )

    def test_a_new_secret_reruns_the_engines_and_the_routers(self):
        self.assertEqual(self.deploy("run")[0], 0)
        self.rig.store.create(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "engine-key-v2", "namespace": NAMESPACE},
                "data": {"api-key": base64.b64encode(b"second-" + b"s" * 40).decode()},
            }
        )
        rotated = {"NARWHAL_KUBERNETES_API_KEY_SECRET": "engine-key-v2/api-key"}
        self.rig.secret = {"name": "engine-key-v2", "key": "api-key"}
        with patch.dict(os.environ, rotated):
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        ran = set(result["data"]["ran"])
        self.assertTrue({f"engine-prepare[{role}]" for role in ENGINES} <= ran)
        self.assertIn("router-start", ran)
        self.assertFalse({"access", "discover"} & ran)
        [router] = [obj for obj in self.derived() if obj["metadata"]["name"] == "router"]
        env = router["spec"]["template"]["spec"]["containers"][0]["env"]
        [key] = [item for item in env if item["name"] == "NARWHAL_ENGINE_KEY"]
        self.assertEqual(key["valueFrom"]["secretKeyRef"]["name"], "engine-key-v2")


class ControlTokenTests(KubernetesTest):
    def test_no_object_log_or_run_file_holds_the_token(self):
        self.assertEqual(self.deploy("run")[0], 0)
        token = CONTROL_SECRET.encode()
        for path in self.run.rglob("*"):
            if path.is_file():
                with self.subTest(path=str(path.relative_to(self.run))):
                    self.assertNotIn(token, path.read_bytes())
                    self.assertNotIn(hashlib.sha256(token).hexdigest().encode(), path.read_bytes())
        for kind in DERIVED:
            for obj in self.rig.store.live(kind, NAMESPACE):
                self.assertNotIn(CONTROL_SECRET, json.dumps(obj))
        for job in self.rig.jobs.values():
            for data in self.rig.files(job["entry"]).values():
                self.assertNotIn(token, data, job["entry"]["name"])
            self.assertNotIn(CONTROL_SECRET, json.dumps(job["job"]))
        for logs in self.rig.store._logs.values():
            self.assertNotIn(CONTROL_SECRET, logs)

    def test_the_routers_and_the_router_checks_read_the_token_from_its_secret(self):
        self.assertEqual(self.deploy("run")[0], 0)
        held = {
            job["entry"]["kind"]
            for job in self.rig.jobs.values()
            if ROUTER_TOKEN_ENV in job["entry"]["env"]
        }
        self.assertEqual(held, {"key-check", "router-check"})
        [router] = [obj for obj in self.derived() if obj["metadata"]["name"] == "router"]
        env = router["spec"]["template"]["spec"]["containers"][0]["env"]
        [token] = [item for item in env if item["name"] == ROUTER_TOKEN_ENV]
        self.assertEqual(token["valueFrom"]["secretKeyRef"], self.rig.control_secret)

    def test_a_token_edited_in_place_restarts_only_the_routers(self):
        self.assertEqual(self.deploy("run")[0], 0)
        kept = json.loads((self.run / credentials.CREDENTIAL_FILE).read_text())
        self.rig.set_key("d4" * 32, self.rig.control_secret)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(set(result["data"]["ran"]), {"router-start"})
        now = json.loads((self.run / credentials.CREDENTIAL_FILE).read_text())
        self.assertEqual((now["salt"], now["hmac"]), (kept["salt"], kept["hmac"]))
        self.assertNotEqual(now["control_hmac"], kept["control_hmac"])
        self.assertEqual(self.deploy("run")[1]["data"]["ran"], [])

    def test_a_new_secret_restarts_only_the_routers(self):
        self.assertEqual(self.deploy("run")[0], 0)
        self.rig.store.create(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "router-token-v2", "namespace": NAMESPACE},
                "data": {"token": base64.b64encode(b"e5" * 32).decode()},
            }
        )
        self.rig.control_secret = {"name": "router-token-v2", "key": "token"}
        rotated = {fleet_resource.CONTROL_TOKEN_SECRET_ENV: "router-token-v2/token"}
        with patch.dict(os.environ, rotated):
            code, plan = self.deploy("plan")
            self.assertEqual(code, 0, plan)
            self.assertEqual(
                {row["stage"] for row in plan["data"]["stages"] if row["runs"]}, {"router-start"}
            )
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(set(result["data"]["ran"]), {"router-start"})
        [router] = [obj for obj in self.derived() if obj["metadata"]["name"] == "router"]
        env = router["spec"]["template"]["spec"]["containers"][0]["env"]
        [token] = [item for item in env if item["name"] == ROUTER_TOKEN_ENV]
        self.assertEqual(token["valueFrom"]["secretKeyRef"]["name"], "router-token-v2")

    def test_a_new_haproxy_image_restarts_only_the_routers(self):
        self.assertEqual(self.deploy("run")[0], 0)
        engines = {
            obj["metadata"]["name"]: obj["metadata"]["uid"]
            for obj in self.derived()
            if obj["kind"] == "StatefulSet" and obj["metadata"]["name"] != "router"
        }
        image = "registry.example/haproxy@sha256:" + "d" * 64
        with patch.dict(os.environ, {fleet_resource.HAPROXY_IMAGE_ENV: image}):
            code, plan = self.deploy("plan")
            self.assertEqual(code, 0, plan)
            self.assertEqual(
                {row["stage"] for row in plan["data"]["stages"] if row["runs"]}, {"router-start"}
            )
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(set(result["data"]["ran"]), {"router-start"})
        live = {obj["metadata"]["name"]: obj for obj in self.derived()}
        self.assertEqual({name: live[name]["metadata"]["uid"] for name in engines}, engines)
        images = {
            container["image"]
            for obj in live.values()
            if obj["kind"] == "Deployment"
            for container in obj["spec"]["template"]["spec"]["containers"]
        }
        self.assertIn(image, images)

    def test_a_fleet_without_the_token_secret_or_an_environment_holding_it_is_refused(self):
        for change, message in (
            ({fleet_resource.CONTROL_TOKEN_SECRET_ENV: ""}, "spec.controlTokenSecret"),
            ({ROUTER_TOKEN_ENV: CONTROL_SECRET}, "holds the router control token"),
        ):
            with self.subTest(message), patch.dict(os.environ, change):
                code, result = self.deploy("plan")
            self.assertEqual(code, 2, result)
            self.assertTrue(any(message in e["message"] for e in result["errors"]), result)


class RbacTests(KubernetesTest):
    def test_a_run_and_its_down_use_only_the_verbs_the_rules_grant(self):
        self.rig.misplace = {"engine-2": "gpu-c"}
        self.assertEqual(self.deploy("run")[0], 0)
        old = self.rig.pods["engine-2"]
        self.rig.pods["engine-2"] = {**old, "metadata": {**old["metadata"], "uid": "new-uid"}}
        self.assertEqual(self.deploy("run")[0], 0)
        self.assertEqual(self.deploy("status")[0], 0)
        self.assertEqual(self.deploy("down")[0], 0)
        granted = {
            (verb, group, resource)
            for rule in (*kubernetes_target.RULES, *kubernetes_target.CLUSTER_RULES)
            for verb in rule["verbs"]
            for group in rule["apiGroups"]
            for resource in rule["resources"]
        }
        used = set()
        for verb, group, resource in self.rig.requests:
            for needed in cluster_client.VERBS[verb]:
                used.add((needed, group, resource))
        self.assertLessEqual(used, granted)
        resources = {resource for _, _, resource in self.rig.requests}
        self.assertNotIn("secrets", resources)
        self.assertFalse({"roles", "rolebindings", "pods/exec"} & resources)
        self.assertEqual(granted - used, set())
