"""The admission gates and policies the Kubernetes target builds."""

import base64
import copy
import dataclasses
import unittest

from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes.objects import Fleet
from narwhal.deployment.spec import fleet_resource
from tests.deployment import chart_fixtures
from tests.deployment.fleet_objects import (
    GROUP,
    INPUTS,
    OTHER,
    OWNER,
    entry,
    everything,
    fleet,
    gate,
    policy_refusals,
    template,
)
from tests.deployment.pod_fixtures import expand


class GateTests(unittest.TestCase):
    def jobs(self, target: Fleet | None = None) -> dict[str, dict]:
        target = target or fleet()
        return {item["name"]: template(objects.job(target, gate(item))) for item in INPUTS["gates"]}

    def test_gate_jobs_run_once_on_their_node(self):
        job = objects.job(fleet(), gate(entry("fabric-node-a-node-b-server")))
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        self.assertEqual(
            job["spec"]["podFailurePolicy"],
            {"rules": [{"action": "Ignore", "onPodConditions": [{"type": "DisruptionTarget"}]}]},
        )
        self.assertEqual(job["spec"]["activeDeadlineSeconds"], 180)
        spec = template(job)
        self.assertEqual(spec["restartPolicy"], "Never")
        self.assertEqual(spec["nodeName"], "node-b")
        self.assertTrue(spec["hostNetwork"])
        [container] = spec["containers"]
        self.assertEqual(container["image"], chart_fixtures.FABRIC_IMAGE)
        self.assertEqual(container["resources"]["limits"], {"rdma.example.com/hca": "1"})

    def test_a_gate_pinned_to_a_node_carries_the_fleets_tolerations(self):
        tolerations = ({"key": "example.com/dedicated", "value": "inference"},)
        tolerant = fleet(tolerations=tolerations)
        for name, pinned in (("fabric-node-a-node-b-server", True), ("preflight", False)):
            with self.subTest(name):
                spec = template(objects.job(tolerant, gate(entry(name))))
                self.assertEqual("nodeName" in spec, pinned)
                if pinned:
                    self.assertEqual(spec["tolerations"], list(tolerations))
                else:
                    self.assertNotIn("tolerations", spec)
                self.assertNotIn("tolerations", template(objects.job(fleet(), gate(entry(name)))))

    def test_a_gates_command_and_variables_reach_its_shell_as_written(self):
        # The kubelet expands `$$` to `$` and `$(NAME)` to a variable the container defines.
        script = 'stage="$target.$$"; echo "$(NARWHAL_GATE_KEEP)" "$(date)"'
        written = gate(
            entry("fabric-node-a-node-b-server"),
            command=["sh", "-c", script],
            env={"PRICE": "$$5 $(NARWHAL_GATE_KEEP)"},
        )
        [container] = template(objects.job(fleet(), written))["containers"]
        defined: dict[str, str] = {}
        for item in container["env"]:
            defined[item["name"]] = expand(item["value"], defined)
        self.assertEqual([expand(part, defined) for part in container["command"]][-1], script)
        self.assertEqual(defined["PRICE"], "$$5 $(NARWHAL_GATE_KEEP)")

    def test_every_narwhal_image_gate_runs_as_the_controllers_user_and_group(self):
        # Not the image's own user, which may be the sidecars' or any other. The sidecars share
        # their published attempts with this primary group. Storage that ignores a client's
        # supplementary groups, as an NFS server started with --manage-gids does, honours the
        # primary group.
        custom = dataclasses.replace(fleet(), run_as_user=2000, run_as_group=3000)
        pinned = {
            "seccompProfile": {"type": "RuntimeDefault"},
            "runAsUser": 2000,
            "runAsGroup": 3000,
            "runAsNonRoot": True,
        }
        for item in INPUTS["gates"]:
            built = gate(item)
            spec = template(objects.job(custom, built))
            narwhal = not built.kind.startswith("fabric-") and built.image is None
            with self.subTest(item["name"]):
                self.assertNotIn("supplementalGroups", spec["securityContext"])
                if narwhal:
                    self.assertEqual(spec["containers"][0]["image"], custom.narwhal_image)
                    self.assertEqual(spec["securityContext"], pinned)
                else:
                    self.assertNotIn("runAsUser", spec["securityContext"])
        pod = {"engines/engine-1/" + "1" * 8: False}
        state = template(objects.job(custom, gate(entry("state-1"), state=pod)))
        self.assertEqual(state["securityContext"], pinned)

    def test_the_runners_gates_get_their_inputs_node_and_identity(self):
        jobs = self.jobs()
        prepare = jobs["prepare-engine-1"]
        mounts = {m["mountPath"]: m for m in prepare["containers"][0]["volumeMounts"]}
        self.assertTrue(mounts["/narwhal-input"]["readOnly"])
        self.assertTrue(mounts["/model"]["readOnly"])
        volumes = {v["name"]: v for v in prepare["volumes"]}
        self.assertEqual(volumes["narwhal-input"]["configMap"]["name"], "prepare-engine-1")
        self.assertEqual(prepare["nodeName"], "node-a")
        probe = jobs["probe-node-a"]
        self.assertTrue(probe["hostNetwork"])
        self.assertEqual(
            probe["containers"][0]["resources"], {"limits": {fleet().rdma_resource: "1"}}
        )
        self.assertEqual(
            probe["containers"][0]["securityContext"],
            {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
        )
        tcp = template(objects.job(fleet(rdma_resource=None), gate(entry("probe-node-a"))))
        self.assertNotIn("resources", tcp["containers"][0])
        verify = jobs["verify-engine-1"]
        self.assertEqual(verify["serviceAccountName"], "narwhal-attestation")
        self.assertTrue(verify["automountServiceAccountToken"])
        discovery = {v["name"]: v for v in jobs["discover-node-a"]["volumes"]}
        self.assertEqual(
            {k: v for k, v in discovery["model"].items() if k != "name"},
            INPUTS["engines"]["modelVolume"],
        )
        own = {v["name"]: v for v in jobs["discover-node-b"]["volumes"]}
        self.assertEqual(own["model"]["hostPath"], {"path": "/models", "type": "Directory"})
        self.assertEqual(jobs["discover-node-b"]["runtimeClassName"], "nvidia")

    def test_only_fabric_and_transfer_jobs_run_on_the_host_network(self):
        for kind in objects.GATE_KINDS:
            with self.subTest(kind):
                settings = {"kind": kind, "node": "node-a", "host_network": True}
                if kind in objects.HOST_NETWORK_KINDS:
                    job = objects.job(fleet(), gate(entry("preflight"), **settings))
                    self.assertTrue(template(job)["hostNetwork"])
                else:
                    with self.assertRaisesRegex(ValueError, "run on the host network"):
                        gate(entry("preflight"), **settings)
        on_host = {
            item["kind"]
            for item in INPUTS["gates"]
            if template(objects.job(fleet(), gate(item))).get("hostNetwork")
        }
        self.assertLessEqual(on_host, set(objects.HOST_NETWORK_KINDS))

    def test_gate_and_haproxy_pods_run_the_runtime_default_seccomp_profile(self):
        pods = [*self.jobs().values(), template(objects.haproxy(fleet())[1])]
        for spec in pods:
            self.assertEqual(spec["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"})

    def test_only_a_sidecar_verify_job_gets_a_token(self):
        for name, spec in self.jobs().items():
            with self.subTest(name):
                verify = name == "verify-engine-1"
                self.assertEqual(spec["automountServiceAccountToken"], verify)
                self.assertEqual("serviceAccountName" in spec, verify)
        for kind in objects.GATE_KINDS:
            if kind == objects.ACCOUNT_KIND:
                continue
            with self.subTest(kind), self.assertRaisesRegex(ValueError, "only a sidecar-verify"):
                gate(entry("preflight"), kind=kind, node="node-a", service_account=True)
        deployment = objects.haproxy(fleet())[1]
        self.assertFalse(template(deployment)["automountServiceAccountToken"])

    def test_only_the_gates_that_call_engines_get_the_key_and_fabric_jobs_are_confined(self):
        jobs = self.jobs()

        def env(job: str) -> dict:
            return {e["name"]: e for e in jobs[job]["containers"][0]["env"]}

        for job in ("preflight", "verify-engine-1", "measure-node-a"):
            self.assertEqual(
                env(job)["NARWHAL_ENGINE_API_KEY"]["valueFrom"]["secretKeyRef"],
                {"name": "engine-credential", "key": "api-key"},
            )
        for job in (
            "discover-node-a",
            "fabric-node-a-node-b-server",
            "probe-node-a",
            "prepare-engine-1",
            "state-1",
        ):
            self.assertNotIn("NARWHAL_ENGINE_API_KEY", env(job))
            self.assertEqual(env(job)["NARWHAL_GATE_KEEP"]["value"], "/narwhal-keep")
        server = jobs["fabric-node-a-node-b-server"]["containers"][0]
        self.assertEqual(
            server["volumeMounts"],
            [
                {
                    "name": "narwhal-state",
                    "mountPath": "/narwhal-keep",
                    "subPath": entry("fabric-node-a-node-b-server")["keep"],
                }
            ],
        )
        self.assertEqual(
            server["securityContext"],
            {
                "allowPrivilegeEscalation": False,
                "capabilities": {"drop": ["ALL"], "add": ["IPC_LOCK"]},
            },
        )
        preflight = {m["mountPath"]: m for m in jobs["preflight"]["containers"][0]["volumeMounts"]}
        self.assertEqual(set(preflight), {"/narwhal-keep"})
        self.assertNotIn("securityContext", jobs["preflight"]["containers"][0])
        unkeyed = {
            e["name"] for e in self.jobs(fleet(api_key=None))["preflight"]["containers"][0]["env"]
        }
        self.assertEqual(unkeyed, {"NARWHAL_GATE_KEEP"})

    def test_a_gate_mounts_only_the_directories_it_names_each_by_its_own_subpath(self):
        work = "deploy/run-1/stages/preflight/attempt-1"
        limits = "deploy/run-1/stages/fleet-limits/attempt-1"
        preflight = gate(entry("preflight"), state={work: True, limits: False})
        [container] = template(objects.job(fleet(), preflight))["containers"]
        state = [m for m in container["volumeMounts"] if m["name"] == "narwhal-state"]
        self.assertEqual(
            state,
            [
                {"name": "narwhal-state", "mountPath": "/narwhal-keep", "subPath": preflight.keep},
                {
                    "name": "narwhal-state",
                    "mountPath": f"/narwhal-state/{limits}",
                    "subPath": limits,
                    "readOnly": True,
                },
                {"name": "narwhal-state", "mountPath": f"/narwhal-state/{work}", "subPath": work},
            ],
        )
        for name, spec in self.jobs().items():
            for mount in spec["containers"][0]["volumeMounts"]:
                if mount["name"] == "narwhal-state":
                    with self.subTest(name, mount=mount["mountPath"]):
                        self.assertRegex(mount["subPath"], r"^(deploy|engines)/")
        refused = {
            "deploy/ or engines/": [
                {"state": {path: False}}
                for path in ("", "runs/example/uid", "deploy", "deploy/../runs", "engines/.x")
            ],
            "whether the gate writes": [{"state": {work: "yes"}}],
        }
        for message, cases in refused.items():
            for overrides in cases:
                with self.subTest(overrides), self.assertRaisesRegex(ValueError, message):
                    gate(entry("preflight"), **overrides)
        for name in ("fabric-node-a-node-b-server", "discover-node-b"):
            with self.subTest(name), self.assertRaisesRegex(ValueError, "controller's own image"):
                gate(entry(name), state={work: True})

    def test_a_gate_that_cannot_run_is_refused(self):
        preflight = entry("preflight")
        refused = {
            "keep": [
                {"keep": keep}
                for keep in ("deploy/../fleet.json", "fleet.json", "deploy/run/.hidden")
            ],
            "invalid variable": [{"env": {"A: b": "1"}}],
            "own": [{"env": {"NARWHAL_GATE_KEEP": "/x"}}],
            "invalid resource": [{"resources": {"cpu x": "1"}}, {"resources": {"cpu": "lots"}}],
            "registry digest": [{"image": "narwhal:latest"}],
            "Kubernetes name": [{"name": "Prepare_1"}, {"name": "x" * 64}, {"node": "Node A"}],
            "no gate kind": [{"kind": "shell"}],
            "list of strings": [{"command": []}],
            "positive whole second": [{"deadline_seconds": 0}],
            "model volume": [{"model_volume": {"emptyDir": {}}}],
            "runs on the node": [{"kind": kind} for kind in objects.NODE_KINDS],
        }
        for message, cases in refused.items():
            for overrides in cases:
                with self.subTest(overrides), self.assertRaisesRegex(ValueError, message):
                    gate(preflight, **overrides)
        server = gate(entry("fabric-node-a-node-b-server"))
        for target, message in (
            (fleet(fabric_image=None), "needs the narwhal-host image"),
            (fleet(rdma_resource=None), "RDMA resource"),
        ):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                objects.job(target, server)
        with self.assertRaisesRegex(ValueError, "engines' ServiceAccount"):
            objects.job(fleet(engine_account=None), gate(entry("verify-engine-1")))

    def test_job_names_are_the_same_on_every_replay_and_differ_by_attempt(self):
        arguments = (OWNER.uid, "fabric-edge", "gpu-a-to-gpu-b", 2, 0)
        name = objects.job_name("fabric-server", *arguments)
        self.assertEqual(name, objects.job_name("fabric-server", *arguments))
        self.assertRegex(name, r"^fabric-server-[0-9a-f]{12}$")
        for index in range(len(arguments)):
            changed = list(arguments)
            changed[index] = changed[index] + 1 if isinstance(changed[index], int) else "x"
            with self.subTest(index):
                self.assertNotEqual(objects.job_name("fabric-server", *changed), name)
        self.assertNotEqual(objects.job_name("fabric-server", OTHER.uid, *arguments[1:]), name)
        longest = max(objects.GATE_KINDS, key=len)
        self.assertLessEqual(len(objects.job_name(longest, *arguments)), 63)
        self.assertNotEqual(
            objects.job_name("state", OWNER.uid, "a", "bc", 1, 0),
            objects.job_name("state", OWNER.uid, "ab", "c", 1, 0),
        )
        with self.assertRaisesRegex(ValueError, "no gate kind"):
            objects.job_name("shell", *arguments)

    def test_inputs_hold_the_gates_files(self):
        prepare = gate(entry("prepare-engine-1"), run="a" * 32)
        files = {"inputs.json": b'{"a": 1}', "gate.py": b"print()"}
        document = objects.inputs(fleet(), prepare, files)
        self.assertEqual(document["metadata"]["name"], "prepare-engine-1")
        self.assertEqual({k: base64.b64decode(v) for k, v in document["binaryData"].items()}, files)
        self.assertEqual(document["metadata"]["labels"][f"{GROUP}/run"], "a" * 32)
        self.assertEqual(document["metadata"]["labels"][f"{GROUP}/gate"], "prepare")
        job = objects.job(fleet(), prepare)
        self.assertEqual(job["metadata"]["labels"][f"{GROUP}/run"], "a" * 32)
        with self.assertRaisesRegex(ValueError, "1 MiB"):
            objects.inputs(fleet(), prepare, {"big": b"x" * objects.INPUTS_BYTES})
        with self.assertRaisesRegex(ValueError, "ConfigMap key"):
            objects.inputs(fleet(), prepare, {"../x": b""})
        with self.assertRaisesRegex(ValueError, "names no inputs"):
            objects.inputs(fleet(), gate(entry("preflight")), files)


GOLDEN_VOLUMES = fleet_resource.VolumePolicy(
    ("persistentVolumeClaim", "hostPath"), host_path_prefixes=("/models",)
)


GOLDEN_RUNTIME_CLASSES = ("nvidia",)


def with_launch_identities(document: dict) -> dict:
    document = copy.deepcopy(document)
    if document["kind"] == "StatefulSet" and document["metadata"]["name"] == "engine":
        spec = template(document)
        for container in [*spec.get("initContainers", []), *spec["containers"]]:
            ids = (10002, 10001) if container["name"] == "attestation" else (0, 0)
            context = container.setdefault("securityContext", {})
            context.update(runAsUser=ids[0], runAsGroup=ids[1])
            context.setdefault("seccompProfile", {"type": "RuntimeDefault"})
    return document


def workloads(documents: list[dict]) -> list[dict]:
    return [d for d in documents if d["kind"] in ("Job", "StatefulSet", "Deployment")]


class PolicyTests(unittest.TestCase):
    def test_every_workload_the_controller_builds_passes_the_policy(self):
        documents = [with_launch_identities(d) for d in workloads(everything())]
        self.assertEqual(
            {d["kind"] for d in documents}, {"Job", "StatefulSet", "Deployment"}, documents
        )
        for document in documents:
            with self.subTest(document["metadata"]["name"]):
                self.assertEqual(
                    policy_refusals(
                        document,
                        volumes=GOLDEN_VOLUMES,
                        runtime_classes=GOLDEN_RUNTIME_CLASSES,
                    ),
                    [],
                )
                self.assertIn(
                    "reserved label",
                    policy_refusals(
                        document,
                        f"system:serviceaccount:{chart_fixtures.NAMESPACE}:x",
                        volumes=GOLDEN_VOLUMES,
                        runtime_classes=GOLDEN_RUNTIME_CLASSES,
                    ),
                )

    def test_the_model_volume_allow_lists_refuse_what_the_controller_refuses(self):
        [document] = [
            d for d in workloads(everything()) if d["metadata"]["name"] == "discover-node-b"
        ]
        refused = {
            "model volume source": fleet_resource.VolumePolicy(),
            "model hostPath": fleet_resource.VolumePolicy(
                ("persistentVolumeClaim", "hostPath"), host_path_prefixes=("/srv",)
            ),
        }
        for rule, volumes in refused.items():
            with self.subTest(rule):
                self.assertIn(
                    rule,
                    policy_refusals(
                        document, volumes=volumes, runtime_classes=GOLDEN_RUNTIME_CLASSES
                    ),
                )
        self.assertEqual(policy_refusals(document, volumes=GOLDEN_VOLUMES), ["RuntimeClass"])
