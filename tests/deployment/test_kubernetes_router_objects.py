"""The router objects the Kubernetes target builds from a fleet."""

import base64
import copy
import gzip
import json
import os
import random
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from narwhal.deployment import fleet_resource
from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes.objects import Fleet, GateJob, Routers
from narwhal.deployment.kubernetes.target import ROUTER_HOME, ROUTERS
from narwhal.runtime.control_token import ROUTER_TOKEN_ENV
from tests import source_tree
from tests.deployment import chart_fixtures
from tests.deployment.fleet_objects import (
    CONTROLLER_NAME,
    CONTROLLER_USER,
    INSTALLER,
    OWNER,
    ROOT,
    ROUTER_FILES,
    ROUTER_GOLDEN,
    by_name,
    everything,
    fleet,
    named,
    policy_refusals,
    router_fleet,
    router_settings,
    spec_only,
    template,
    unpacked,
)
from tests.deployment.pod_fixtures import POD_IP, SECRET_VALUE, expand


def gate_of(kind: str) -> GateJob:
    return GateJob(
        name=f"{kind}-job",
        kind=kind,
        command=["true"],
        deadline_seconds=60,
        keep=f"deploy/run/jobs/{kind}",
        node="node-a" if kind in objects.NODE_KINDS else None,
        host_network=kind in objects.HOST_NETWORK_KINDS,
        service_account=kind == objects.ACCOUNT_KIND,
    )


def sixteen_engine_files(engines: int) -> dict[str, bytes]:
    generator = random.Random(engines)
    iids = [f"n{n}" for n in range(1, engines + 1)]
    lengths = [256, 4096, 8190]
    attempts, groups = [], []
    for producer in iids:
        for consumer in iids:
            if producer == consumer:
                continue
            for target in lengths:
                attempts.extend(
                    {
                        "producer": producer,
                        "consumer": consumer,
                        "target_input_tokens": target,
                        "requested_output_tokens": 4,
                        "attempt": attempt,
                        "round": None,
                        "actual_input_tokens": target - generator.randint(0, 1),
                        "prefill_seconds": generator.uniform(0.01, 0.2),
                        "first_token_seconds": generator.uniform(0.1, 0.9),
                        "status": "completed",
                    }
                    for attempt in range(1, 101)
                )
                groups.append(
                    {
                        "producer": producer,
                        "consumer": consumer,
                        "target_input_tokens": target,
                        "completed": 100,
                        "failed": 0,
                        "p99_seconds": generator.random(),
                        "maximum_seconds": generator.random(),
                        "candidate_deadline_s": generator.random(),
                    }
                )
    calibration = {
        "schema": "narwhal.first-token-calibration",
        "schema_version": 1,
        "engine_urls": {iid: f"http://engine-{iid[1:]}.engines.example.svc:8000" for iid in iids},
        "input_tokens": lengths,
        "samples_per_group": 100,
        "groups": groups,
        "attempts": attempts,
    }
    profiles = {
        "profiles": [
            {
                "iid": iid,
                "prefill_ms_per_token": generator.random(),
                "decode_ms": generator.random(),
            }
            for iid in iids
        ]
    }
    return {
        "fleet.json": json.dumps({"engines": [{"iid": iid} for iid in iids]}, indent=2).encode(),
        "profiles.json": json.dumps(profiles, indent=2).encode(),
        "first-token-calibration.json": (json.dumps(calibration, indent=2) + "\n").encode(),
    }


def router_set(target: Fleet | None = None, settings: Routers | None = None) -> dict:
    [found] = [
        d
        for d in objects.routers(target or router_fleet(), settings or router_settings())
        if d["kind"] == "StatefulSet"
    ]
    return found


def without_release(document: dict) -> dict:
    document = spec_only(document)
    pod = document["spec"].get("template", {}).get("spec", {})
    for constraint in pod.get("topologySpreadConstraints", []):
        constraint["labelSelector"]["matchLabels"].pop("app.kubernetes.io/instance", None)
    if pod:
        pod.pop("securityContext", None)
        pod.pop("initContainers", None)
        added = (
            objects.TMP_VOLUME,
            objects.DEPLOYMENT_STATUS,
            objects.STATE_VOLUME,
            objects.ROUTER_FLEET_VOLUME,
            objects.ROUTER_PACKED_VOLUME,
        )
        pod["volumes"] = [v for v in pod["volumes"] if v["name"] not in added]
        for container in pod["containers"]:
            container.pop("securityContext", None)
            container["command"][3] = "<router start>"
            if "--deployment-status" in container["command"]:
                at = container["command"].index("--deployment-status")
                del container["command"][at : at + 2]
            container["volumeMounts"] = [
                m for m in container["volumeMounts"] if m["name"] not in added
            ]
    return document


# The chart's admission policy, mirrored in Python for workloads a requester creates: the CEL
# cannot run here. Each entry is one of the policy's validations, in its order.
POLICY = ROOT / "deploy" / "helm" / "narwhal" / "templates" / "admission-policy.yaml"


class RouterTests(unittest.TestCase):
    def test_the_router_pair_matches_the_chart(self):
        built = by_name(objects.routers(router_fleet(), router_settings()))
        rendered = by_name(ROUTER_GOLDEN["rendered"])
        [files] = [key for key in built if key[0] == "ConfigMap"]
        self.assertEqual(files[1], router_settings().fleet_map() + "-0")
        del built[files]
        self.assertEqual(sorted(built), [("Service", "routers"), ("StatefulSet", "router")])
        self.assertEqual(sorted(built), sorted(rendered))
        self.assertEqual(
            template(built[("StatefulSet", "router")]).pop("terminationGracePeriodSeconds"), 40
        )
        [router] = template(built[("StatefulSet", "router")])["containers"]
        self.assertEqual(
            router.pop("readinessProbe"),
            {
                "httpGet": {"path": "/health", "port": "http"},
                "periodSeconds": 2,
                "timeoutSeconds": 2,
                "failureThreshold": 3,
            },
        )
        for key, document in rendered.items():
            with self.subTest(kind=key[0], name=key[1]):
                self.assertEqual(without_release(built[key]), without_release(document))
        [container] = template(rendered[("StatefulSet", "router")])["containers"]
        chart = container["command"][3]
        self.assertIn("import sys\n\nname = ", chart)
        self.assertEqual(
            objects.ROUTER_START,
            chart.replace("import sys\n\n", "import sys\n\n" + objects.ROUTER_VOLUME_CHECK, 1),
        )
        [built_container] = template(router_set())["containers"]
        self.assertEqual(built_container["command"][3], objects.ROUTER_START)

    def test_a_router_pod_outlasts_its_graceful_timeout(self):
        def grace(fleet: bytes, *args: str) -> int:
            files = {**ROUTER_FILES, "fleet.json": fleet}
            settings = router_settings(files=files, args=args)
            return template(router_set(settings=settings))["terminationGracePeriodSeconds"]

        self.assertEqual(grace(ROUTER_FILES["fleet.json"]), 40)
        configured = b'{"model": "m", "serving": {"graceful_timeout_s": 90.0}}'
        self.assertEqual(grace(configured), 100)
        self.assertEqual(grace(configured, "--graceful-timeout", "5"), 15)
        self.assertEqual(grace(configured, "--graceful-timeout=5", "--shutdown-drain", "2.5"), 18)

    def test_the_routers_export_the_runs_status(self):
        statefulset = router_set()
        spec = template(statefulset)
        [container] = spec["containers"]
        command = container["command"]
        path = command[command.index("--deployment-status") + 1]
        self.assertEqual(path, "/narwhal-deployment/deployment-status.json")
        [mount] = [m for m in container["volumeMounts"] if m["name"] == objects.DEPLOYMENT_STATUS]
        self.assertEqual(mount, {**mount, "mountPath": "/narwhal-deployment", "readOnly": True})
        [volume] = [v for v in spec["volumes"] if v["name"] == objects.DEPLOYMENT_STATUS]
        self.assertEqual(
            volume["configMap"],
            {"name": objects.DEPLOYMENT_STATUS, "optional": True, "defaultMode": 0o444},
        )
        self.assertEqual(policy_refusals(statefulset), [])
        document = {"schema": "narwhal.deployment-status", "schema_version": 1, "stages": []}
        built = objects.deployment_status(router_fleet(), document)
        self.assertEqual(built["metadata"]["name"], volume["configMap"]["name"])
        self.assertTrue(objects.controlled(OWNER, built))
        self.assertEqual(json.loads(built["data"][objects.DEPLOYMENT_STATUS_KEY]), document)
        self.assertEqual(Path(path).name, objects.DEPLOYMENT_STATUS_KEY)
        with self.assertRaisesRegex(ValueError, "1 MiB"):
            objects.deployment_status(router_fleet(), {"stages": ["x" * objects.INPUTS_BYTES]})

    def test_a_router_pod_mounts_no_network_storage(self):
        # A router that exits on a node cut off from an NFS server mounted `hard` hangs in the
        # unmount, and so does the node's shutdown. The router reads the fleet file, profiles
        # and calibration from an emptyDir mounted where fleet-limits wrote them, which its init
        # container fills from ConfigMaps.
        documents = objects.routers(router_fleet(), router_settings(storage_class="", size=""))
        [statefulset] = [d for d in documents if d["kind"] == "StatefulSet"]
        spec = template(statefulset)
        self.assertEqual([v for v in spec["volumes"] if "persistentVolumeClaim" in v], [])
        self.assertNotIn(objects.STATE_VOLUME, [v["name"] for v in spec["volumes"]])
        [container] = spec["containers"]
        folder = router_settings().fleet_file.rpartition("/")[0]
        [mount] = [m for m in container["volumeMounts"] if m["name"] == objects.ROUTER_FLEET_VOLUME]
        self.assertEqual(
            mount,
            {
                "name": objects.ROUTER_FLEET_VOLUME,
                "mountPath": f"{objects.STATE_MOUNT}/{folder}",
                "readOnly": True,
            },
        )
        command = container["command"]
        self.assertEqual(
            command[command.index("--fleet") + 1], f"{objects.STATE_MOUNT}/{folder}/fleet.json"
        )
        volumes = {v["name"]: v for v in spec["volumes"]}
        self.assertEqual(set(volumes[objects.ROUTER_FLEET_VOLUME]), {"name", "emptyDir"})
        [files] = [d for d in documents if d["kind"] == "ConfigMap"]
        self.assertEqual(
            volumes[objects.ROUTER_PACKED_VOLUME]["projected"]["sources"],
            [{"configMap": {"name": files["metadata"]["name"]}}],
        )
        self.assertEqual(unpacked(documents), ROUTER_FILES)
        self.assertTrue(files["immutable"])
        self.assertTrue(objects.controlled(OWNER, files))
        self.assertEqual(policy_refusals(statefulset), [])
        claimed = router_set()
        self.assertEqual(
            [v for v in template(claimed)["volumes"] if "persistentVolumeClaim" in v], []
        )
        self.assertEqual(
            [c["metadata"]["name"] for c in claimed["spec"]["volumeClaimTemplates"]],
            [objects.ROUTER_VOLUME],
        )

    def test_the_init_container_gives_the_router_exactly_the_pinned_files(self):
        documents = objects.routers(router_fleet(), router_settings())
        [unpack] = template(router_set())["initContainers"]
        self.assertEqual(unpack["image"], router_fleet().narwhal_image)
        self.assertEqual(
            unpack["securityContext"],
            {
                "allowPrivilegeEscalation": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]},
            },
        )
        maps = [d for d in documents if d["kind"] == "ConfigMap"]
        with tempfile.TemporaryDirectory() as scratch:
            source, target = Path(scratch, "packed"), Path(scratch, "fleet")
            for directory in (source, target):
                directory.mkdir()

            def run() -> str:
                command = unpack["command"]
                argv = [command[3], expand(command[4], {}), str(source), str(target)]
                with patch.object(sys, "argv", argv):
                    try:
                        exec(command[3], {"__name__": "__main__"})
                    except SystemExit as stop:
                        return str(stop)
                return ""

            for document in maps:
                for key, value in document["binaryData"].items():
                    Path(source, key).write_bytes(base64.b64decode(value))
            Path(source, "..data").mkdir()
            self.assertEqual(run(), "")
            found = {path.name: path.read_bytes() for path in target.iterdir()}
            self.assertEqual(found, ROUTER_FILES)
            self.assertEqual(Path(target, "fleet.json").stat().st_mode & 0o777, 0o444)
            [key] = [k for k in maps[0]["binaryData"] if k.startswith("profiles.json")]
            original = Path(source, key).read_bytes()
            Path(source, key).write_bytes(gzip.compress(b'{"profiles": [2]}\n', mtime=0))
            self.assertIn("differs from the SHA-256", run())
            Path(source, key).unlink()
            self.assertIn("lacks parts of profiles.json", run())
            Path(source, key).write_bytes(original)
            Path(source, "extra.json.gz.0").write_bytes(original)
            self.assertIn("no part of a file the pod pins", run())

    def test_the_router_files_of_sixteen_engines_fit(self):
        files = sixteen_engine_files(16)
        self.assertGreater(len(files["first-token-calibration.json"]), 20 * 1024 * 1024)
        settings = router_settings(files=files)
        documents = objects.routers(router_fleet(), settings)
        maps = [d for d in documents if d["kind"] == "ConfigMap"]
        self.assertGreater(len(maps), 1)
        self.assertLessEqual(len(maps), objects.ROUTER_FLEET_MAPS)
        for document in maps:
            with self.subTest(document["metadata"]["name"]):
                size = sum(
                    len(key) + len(base64.b64decode(value))
                    for key, value in document["binaryData"].items()
                )
                self.assertLessEqual(size, objects.INPUTS_BYTES)
                self.assertLess(len(json.dumps(document)), 3 * 1024 * 1024)
                self.assertTrue(document["metadata"]["name"].startswith(settings.fleet_map()))
        self.assertEqual(unpacked(documents), files)
        volumes = {v["name"]: v for v in template(router_set(settings=settings))["volumes"]}
        limit = volumes[objects.ROUTER_FLEET_VOLUME]["emptyDir"]["sizeLimit"]
        self.assertGreater(
            int(limit.removesuffix("Mi")) * 1024 * 1024, sum(map(len, files.values()))
        )

    def test_a_new_fleet_file_gets_a_new_configmap(self):
        first = router_settings()
        again = router_settings(files=dict(ROUTER_FILES))
        changed = router_settings(files={**ROUTER_FILES, "profiles.json": b'{"profiles": [1]}\n'})
        self.assertEqual(first.fleet_map(), again.fleet_map())
        self.assertNotEqual(first.fleet_map(), changed.fleet_map())
        self.assertRegex(first.fleet_map(), r"^router-fleet-[0-9a-f]{12}$")
        before, after = template(router_set(settings=first)), template(router_set(settings=changed))

        def sources(spec: dict) -> list[str]:
            [packed] = [v for v in spec["volumes"] if v["name"] == objects.ROUTER_PACKED_VOLUME]
            return [source["configMap"]["name"] for source in packed["projected"]["sources"]]

        self.assertEqual(sources(after), [f"{changed.fleet_map()}-0"])
        self.assertNotEqual(sources(before), sources(after))
        self.assertNotEqual(
            before["initContainers"][0]["command"], after["initContainers"][0]["command"]
        )
        with self.assertRaisesRegex(ValueError, "hold no fleet.json"):
            router_settings(files={"profiles.json": b"{}"})
        with self.assertRaisesRegex(ValueError, "not a ConfigMap key"):
            router_settings(files={**ROUTER_FILES, "../x": b"{}"})
        noise = os.urandom(objects.ROUTER_FLEET_MAPS * objects.INPUTS_BYTES)
        with self.assertRaisesRegex(ValueError, "more than 16"):
            objects.router_fleet(
                router_fleet(), router_settings(files={**ROUTER_FILES, "big.json": noise})
            )

    def test_routers_without_a_storage_class_keep_their_state_on_their_node(self):
        # A router on a network volume that its node cut off from the server cannot exit: the
        # kernel flushes the open journal at exit and waits for the server for ever.
        statefulset = router_set(settings=router_settings(storage_class="", size=""))
        self.assertNotIn("volumeClaimTemplates", statefulset["spec"])
        spec = template(statefulset)
        volumes = {volume["name"]: volume for volume in spec["volumes"]}
        self.assertEqual(
            volumes[objects.ROUTER_VOLUME],
            {"name": objects.ROUTER_VOLUME, "emptyDir": {"sizeLimit": "1Gi"}},
        )
        [container] = spec["containers"]
        self.assertIn(
            {"name": objects.ROUTER_VOLUME, "mountPath": objects.ROUTER_HOME},
            container["volumeMounts"],
        )
        self.assertEqual(policy_refusals(statefulset), [])
        sized = router_set(settings=router_settings(storage_class="", size="256Mi"))
        volumes = {volume["name"]: volume for volume in template(sized)["volumes"]}
        self.assertEqual(volumes[objects.ROUTER_VOLUME]["emptyDir"], {"sizeLimit": "256Mi"})
        claimed = router_set()
        self.assertEqual(len(claimed["spec"]["volumeClaimTemplates"]), 1)
        names = [volume["name"] for volume in template(claimed)["volumes"]]
        self.assertNotIn(objects.ROUTER_VOLUME, names)

    def test_haproxy_spreads_over_nodes_and_leaves_a_lost_node_sooner(self):
        [deployment] = [d for d in objects.haproxy(fleet()) if d["kind"] == "Deployment"]
        spec = template(deployment)
        [spread] = spec["topologySpreadConstraints"]
        self.assertEqual(spread["topologyKey"], "kubernetes.io/hostname")
        self.assertEqual(spread["whenUnsatisfiable"], "DoNotSchedule")
        self.assertEqual(spread["nodeTaintsPolicy"], "Honor")
        self.assertEqual(
            spread["labelSelector"]["matchLabels"], deployment["spec"]["selector"]["matchLabels"]
        )
        self.assertEqual(
            {(t["key"], t["effect"], t["tolerationSeconds"]) for t in spec["tolerations"]},
            {
                ("node.kubernetes.io/unreachable", "NoExecute", 30),
                ("node.kubernetes.io/not-ready", "NoExecute", 30),
            },
        )
        self.assertEqual(policy_refusals(deployment), [])
        self.assertNotIn("tolerations", template(router_set()))
        self.assertEqual(template(router_set())["topologySpreadConstraints"][0]["maxSkew"], 1)

    def test_haproxy_runs_one_pod_per_engine_node_up_to_two(self):
        self.assertEqual(objects.haproxy_replicas(["a"]), 1)
        self.assertEqual(objects.haproxy_replicas(["a", "a", "a"]), 1)
        self.assertEqual(objects.haproxy_replicas(["a", "b"]), 2)
        self.assertEqual(objects.haproxy_replicas(["a", "b", "c"]), 2)
        self.assertEqual(objects.haproxy_replicas([]), 1)

    def test_the_routers_names_agree_with_haproxy_the_target_and_the_chart(self):
        statefulset = router_set()
        names = tuple(f"{statefulset['metadata']['name']}-{n}" for n in range(2))
        self.assertEqual(statefulset["spec"]["replicas"], 2)
        self.assertNotIn("ordinals", statefulset["spec"])
        self.assertEqual(names, objects.ROUTER_PODS)
        self.assertEqual(names, ROUTERS)
        self.assertEqual(objects.ROUTER_HOME, ROUTER_HOME)
        self.assertEqual(statefulset["spec"]["serviceName"], objects.ROUTER_SERVICE)
        config = objects.haproxy_config(chart_fixtures.NAMESPACE, "cluster.example")
        for pod in names:
            self.assertIn(
                f"{pod}.routers.{chart_fixtures.NAMESPACE}.svc.cluster.example:8000", config
            )
        helpers = (ROOT / "deploy/helm/narwhal/templates/_helpers.tpl").read_text()
        [name] = re.findall(r'define "narwhal.routerName" -}}\n(\S+)\n', helpers)
        self.assertEqual(name, objects.ROUTER_ACCOUNT)
        self.assertEqual(objects.ROUTER_LEASE, objects.ROUTER_ACCOUNT)

    def test_the_cold_start_procedure_makes_the_lease_the_routers_cannot_create(self):
        access = (ROOT / "deploy/helm/narwhal/templates/router-access.yaml").read_text()
        [verbs] = re.findall(
            r"resources: \[leases\]\n\s+resourceNames: \[.+\]\n\s+verbs: (.+)", access
        )
        self.assertNotIn("create", verbs)
        guide = (ROOT / "docs/deploy/Kubernetes.md").read_text()
        [step] = [line for line in guide.splitlines() if "start the pair cold" in line]
        cold = step[step.index("start the pair cold") :]
        self.assertLess(
            cold.index("delete the router claims and the Lease"), cold.index("helm upgrade")
        )

    def test_router_0_claims_the_lease_first_until_it_holds_a_handoff(self):
        [container] = template(router_set())["containers"]
        self.assertEqual(container["workingDir"], "/narwhal-router")
        variables = {
            "NARWHAL_POD_IP": POD_IP,
            "NARWHAL_ROUTERS_DOMAIN": container["env"][2]["value"],
        }
        argv = [expand(part, variables) for part in container["command"]]
        self.assertEqual(
            argv[argv.index("--fleet") + 1],
            "/narwhal-state/deploy/run-1/stages/fleet-limits/fleet.json",
        )
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        folder = Path(scratch.name)
        handoff = folder / "router-state.json"
        fleet_file = folder / "fleet.json"
        fleet_file.write_text(json.dumps({"recovery": {"state_path": str(handoff)}}))
        argv[argv.index("--fleet") + 1] = str(fleet_file)
        domain = f"routers.{chart_fixtures.NAMESPACE}.svc.cluster.example:8000"
        first, second = f"http://router-1.{domain}", f"http://router-0.{domain}"
        cases = (
            ("router-0", False, ["--standby-of", first, "--first-start-primary"]),
            ("router-1", False, ["--standby-of", second]),
            ("router-0", True, ["--standby-of", first]),
            ("router-1", True, ["--standby-of", second]),
        )
        for name, saved, standby in cases:
            with self.subTest(name=name, saved=saved):
                handoff.unlink(missing_ok=True)
                if saved:
                    handoff.write_text("{}")
                executed: list[list[str]] = []
                environment = {**variables, "NARWHAL_POD_NAME": name}
                with (
                    patch.dict(os.environ, environment),
                    patch("os.getcwd", return_value=str(folder)),
                    patch.object(sys, "argv", ["-c", *argv[4:]]),
                    patch.object(sys, "executable", "python3"),
                    patch("os.execv", lambda path, args, found=executed: found.append(args)),
                ):
                    exec(argv[3], {"__name__": "__main__"})
                [args] = executed
                self.assertEqual(args[:5], ["python3", "-I", "-m", "narwhal.cli", "--fleet"])
                tail = ["--router-id", name, *standby]
                self.assertEqual(args[-len(tail) :], tail)
                self.assertEqual(args[args.index("--kubernetes-lease") + 1], "narwhal-router")
                self.assertNotIn("--lease-path", args)
                self.assertEqual(args[args.index("--host") + 1], POD_IP)
                self.assertEqual(args[args.index("--lease-ttl") + 1], "6")

    def test_only_the_router_container_holds_the_lease_token(self):
        spec = template(router_set())
        self.assertEqual(spec["serviceAccountName"], "narwhal-router")
        self.assertFalse(spec["automountServiceAccountToken"])
        [api] = [volume for volume in spec["volumes"] if volume["name"] == "narwhal-api"]
        sources = api["projected"]["sources"]
        self.assertEqual(
            sources[0], {"serviceAccountToken": {"path": "token", "expirationSeconds": 3600}}
        )
        self.assertEqual(sources[1]["configMap"]["name"], "kube-root-ca.crt")
        self.assertEqual(
            sources[2]["downwardAPI"]["items"][0]["fieldRef"]["fieldPath"], "metadata.namespace"
        )
        [unpack] = spec["initContainers"]
        self.assertNotIn("narwhal-api", [m["name"] for m in unpack["volumeMounts"]])
        [container] = spec["containers"]
        [mount] = [m for m in container["volumeMounts"] if m["name"] == "narwhal-api"]
        self.assertEqual(mount["mountPath"], "/var/run/secrets/kubernetes.io/serviceaccount")
        self.assertTrue(mount["readOnly"])
        self.assertEqual([v for v in spec["volumes"] if "persistentVolumeClaim" in v], [])
        for document in everything():
            if document["kind"] in ("StatefulSet", "Deployment", "Job"):
                with self.subTest(kind=document["kind"], name=document["metadata"]["name"]):
                    account = template(document).get("serviceAccountName")
                    self.assertEqual(
                        account == "narwhal-router", document["metadata"]["name"] == "router"
                    )

    def test_each_router_runs_unprivileged_on_a_read_only_root(self):
        spec = template(router_set())
        self.assertEqual(
            spec["securityContext"],
            {
                "runAsNonRoot": True,
                "runAsUser": 10001,
                "runAsGroup": 10001,
                "fsGroup": 10001,
                "fsGroupChangePolicy": "OnRootMismatch",
                "seccompProfile": {"type": "RuntimeDefault"},
            },
        )
        for container in [*spec.get("initContainers", []), *spec["containers"]]:
            with self.subTest(container["name"]):
                self.assertEqual(
                    container["securityContext"],
                    {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                )
        custom = template(router_set(router_fleet(run_as_user=2000, run_as_group=3000)))
        self.assertEqual(
            {k: custom["securityContext"][k] for k in ("runAsUser", "runAsGroup", "fsGroup")},
            {"runAsUser": 2000, "runAsGroup": 3000, "fsGroup": 3000},
        )
        for value in (0, -1, 2**31, True, "10001"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "non-root"):
                router_fleet(run_as_user=value)
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "non-root"):
                router_fleet(run_as_group=value)

    def test_the_router_writes_only_its_own_volume_and_scratch(self):
        spec = template(router_set())
        [container] = spec["containers"]
        volumes = {volume["name"]: volume for volume in spec["volumes"]}
        writable = {}
        for mount in container["volumeMounts"]:
            if not mount.get("readOnly"):
                writable[mount["mountPath"]] = mount["name"]
        self.assertEqual(writable, {"/narwhal-router": "router-state", "/tmp": "tmp"})
        self.assertEqual(volumes["tmp"], {"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}})
        [claim] = router_set()["spec"]["volumeClaimTemplates"]
        self.assertEqual(claim["metadata"]["name"], "router-state")
        argv = container["command"]
        work = Path(container["workingDir"])
        handoff = Path(ROUTER_HOME) / "router-state.json"
        written = [
            Path(argv[argv.index("--journal") + 1]),
            handoff,
            handoff.with_name(f".{handoff.name}.1.0.tmp"),
            work / "runs" / "state.json",
        ]
        for path in written:
            with self.subTest(path=str(path)):
                self.assertTrue(any(path.is_relative_to(mount) for mount in writable), path)

    def test_no_one_but_the_controller_runs_as_its_account_or_mounts_the_state_claim(self):
        from tools.maintenance import chart_live

        workstation = f"user:{chart_live.WORKSTATION}"
        for name, case in chart_live.workstation_refused("fleet").items():
            if case.document["kind"] == "Pod":
                continue
            with self.subTest(name):
                rule = {
                    chart_live.ACCOUNT: "controller ServiceAccount",
                    chart_live.ROUTER_ACCOUNT: "router ServiceAccount",
                }.get(case.words, "state claim")
                self.assertIn(rule, policy_refusals(case.document, workstation))
        admitted = chart_live.admitted(chart_fixtures.NAMESPACE, "fleet")
        export = admitted["an export Job"].document
        self.assertEqual(policy_refusals(export), [])
        self.assertIn("state claim", policy_refusals(export, workstation))
        deployment = chart_live._workload(
            "Deployment",
            CONTROLLER_NAME,
            objects.labels("controller"),
            chart_live._plain(
                serviceAccountName=CONTROLLER_NAME,
                volumes=[{"name": "s", "persistentVolumeClaim": {"claimName": "narwhal-state"}}],
            ),
        )
        self.assertEqual(policy_refusals(deployment, INSTALLER), [])
        self.assertEqual(
            policy_refusals(deployment, "user:editor"), ["controller ServiceAccount", "state claim"]
        )
        runs = f"runs/{chart_fixtures.NAMESPACE}/{OWNER.uid}"
        for name, mount in {
            "the root": {"mountPath": "/narwhal-state"},
            "the salt": {"mountPath": "/s", "subPath": f"{runs}/run.salt", "readOnly": True},
            "the HMACs": {
                "mountPath": "/s",
                "subPath": f"{runs}/credential.json",
                "readOnly": True,
            },
            "a run directory": {"mountPath": "/s", "subPath": runs, "readOnly": True},
            "a writable record": {"mountPath": "/s", "subPath": f"{runs}/run.json"},
            "another tree": {"mountPath": "/s", "subPath": "other/x"},
        }.items():
            with self.subTest(name):
                forged = copy.deepcopy(export)
                [container] = template(forged)["containers"]
                container["volumeMounts"].append({"name": "state", **mount})
                self.assertEqual(policy_refusals(forged), ["state subPath"])

    def test_the_controllers_jobs_mount_the_state_claim_only_by_subpath(self):
        from tools.maintenance import chart_live

        namespace = chart_fixtures.NAMESPACE
        for name, case in chart_live.admitted(namespace, "fleet").items():
            if case.document["kind"] != "Pod" and case.user == CONTROLLER_USER:
                with self.subTest(name):
                    self.assertEqual(policy_refusals(case.document), [])
        cases = chart_live.refused("fleet", namespace).items()
        subpath = {name: case for name, case in cases if case.words == chart_live.SUBPATH}
        self.assertEqual(len(subpath), 4)
        for name, case in subpath.items():
            with self.subTest(name):
                self.assertEqual(case.user, CONTROLLER_USER)
                self.assertEqual(policy_refusals(case.document), ["state subPath"])
        state = {
            name: case
            for name, case in cases
            if case.words == chart_live.STATE and case.user == CONTROLLER_USER
        }
        self.assertEqual(len(state), 3)
        for name, case in state.items():
            with self.subTest(name):
                self.assertIn("state claim", policy_refusals(case.document))

    def test_the_router_pair_passes_the_charts_admission_policy(self):
        validations = POLICY.read_text().split("  validations:\n", 1)[1].split("\n---", 1)[0]
        self.assertEqual(validations.count("\n    - expression:") + 1, 31)
        statefulset = router_set()
        self.assertEqual(policy_refusals(statefulset), [])
        self.assertEqual(
            policy_refusals(statefulset, f"system:serviceaccount:{chart_fixtures.NAMESPACE}:x"),
            ["reserved label", "router ServiceAccount"],
        )
        broken = {
            "seccomp": lambda pod, c: pod["securityContext"].update(
                seccompProfile={"type": "Unconfined"}
            ),
            "image digest": lambda pod, c: c.update(image="registry.example/narwhal:latest"),
            "capabilities": lambda pod, c: c["securityContext"]["capabilities"].update(
                add=["NET_ADMIN"]
            ),
            "host network": lambda pod, c: pod.update(hostNetwork=True),
            "privileged": lambda pod, c: c["securityContext"].update(privileged=True),
            "volume types": lambda pod, c: pod["volumes"].append(
                {"name": "host", "hostPath": {"path": "/"}}
            ),
        }
        for rule, breaks in broken.items():
            with self.subTest(rule):
                document = copy.deepcopy(statefulset)
                pod = template(document)
                breaks(pod, pod["containers"][0])
                self.assertIn(rule, policy_refusals(document))
        pod = template(statefulset)
        self.assertEqual(pod["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"})
        self.assertNotIn("add", pod["containers"][0]["securityContext"]["capabilities"])
        self.assertTrue(re.search(fleet_resource._DIGEST, pod["containers"][0]["image"]))

    def test_the_engines_may_not_run_as_the_routers_service_account(self):
        with self.assertRaisesRegex(ValueError, "may not be narwhal-router"):
            fleet(engine_account="narwhal-router")

    def test_the_routers_never_share_a_node_while_another_can_take_one(self):
        statefulset = router_set()
        [constraint] = template(statefulset)["topologySpreadConstraints"]
        self.assertEqual(
            constraint,
            {
                "maxSkew": 1,
                "topologyKey": "kubernetes.io/hostname",
                "whenUnsatisfiable": "DoNotSchedule",
                "nodeTaintsPolicy": "Honor",
                "labelSelector": {"matchLabels": statefulset["spec"]["selector"]["matchLabels"]},
            },
        )
        self.assertEqual(
            statefulset["spec"]["selector"]["matchLabels"],
            {"app.kubernetes.io/name": "narwhal", "app.kubernetes.io/component": "router"},
        )

    def test_only_the_router_container_gets_the_engine_key(self):
        [container] = template(router_set())["containers"]
        self.assertEqual(
            container["env"][-2],
            {
                "name": "NARWHAL_ENGINE_API_KEY",
                "valueFrom": {"secretKeyRef": {"name": "engine-credential", "key": "api-key"}},
            },
        )
        [bare] = template(router_set(router_fleet(api_key=None)))["containers"]
        self.assertNotIn("NARWHAL_ENGINE_API_KEY", json.dumps(bare))
        self.assertNotIn(
            SECRET_VALUE, json.dumps(objects.routers(router_fleet(), router_settings()))
        )

    def test_the_routers_and_only_the_control_gates_get_the_control_token(self):
        [container] = template(router_set())["containers"]
        token = {
            "name": ROUTER_TOKEN_ENV,
            "valueFrom": {"secretKeyRef": {"name": "router-token", "key": "token"}},
        }
        self.assertEqual(container["env"][-1], token)
        held = {
            kind
            for kind in objects.GATE_KINDS
            if ROUTER_TOKEN_ENV in json.dumps(template(objects.job(fleet(), gate_of(kind))))
        }
        self.assertEqual(held, {"key-check", "router-check"})
        with self.assertRaisesRegex(ValueError, "spec.controlTokenSecret"):
            objects.routers(router_fleet(control_token=None), router_settings())

    def test_a_fleets_router_option_reaches_narwhal_serve_as_written(self):
        written = ("--log-level", "$(NARWHAL_ENGINE_API_KEY)", "$$x")
        [container] = template(router_set(settings=router_settings(args=written)))["containers"]
        variables = {"NARWHAL_ENGINE_API_KEY": SECRET_VALUE, "NARWHAL_POD_IP": POD_IP}
        argv = [expand(part, variables) for part in container["command"]]
        self.assertEqual(tuple(argv[-3:]), written)
        self.assertNotIn(SECRET_VALUE, argv)

    def test_router_settings_come_from_the_fleet_spec(self):
        spec = {"storageClassName": "local-path", "size": "2Gi", "args": ["--lease-ttl", "6"]}
        self.assertEqual(
            Routers.of(spec, "deploy/run-1/fleet.json", ROUTER_FILES),
            Routers(
                "deploy/run-1/fleet.json", ROUTER_FILES, "local-path", "2Gi", ("--lease-ttl", "6")
            ),
        )
        self.assertEqual(
            Routers.of(
                {"storageClassName": "a", "size": "1Gi"}, "deploy/r/f.json", {"f.json": b"{}"}
            ).args,
            (),
        )

    def test_router_settings_that_cannot_run_the_pair_are_refused(self):
        for fleet_file in (
            "../fleet.json",
            "/fleet.json",
            "a/../../fleet.json",
            "fleet.json\nx",
            ".hidden/fleet.json",
            "fleet.yaml",
            "a//fleet.json",
            "fleet.json",
            "runs/example/uid/fleet.json",
            "deploy/fleet.json",
        ):
            with (
                self.subTest(fleet_file=fleet_file),
                self.assertRaisesRegex(ValueError, "fleet file"),
            ):
                router_settings(fleet_file=fleet_file)
        with self.assertRaisesRegex(ValueError, "storage class"):
            router_settings(storage_class="Local_Path")
        with self.assertRaisesRegex(ValueError, "quantity"):
            router_settings(size="2 GiB")
        with self.assertRaisesRegex(ValueError, "quantity"):
            router_settings(storage_class="", size="2 GiB")
        with self.assertRaisesRegex(ValueError, "claim needs a size"):
            router_settings(size="")
        with self.assertRaisesRegex(ValueError, "at most 32"):
            router_settings(args=("--log-level", "info") * 17)
        with self.assertRaisesRegex(ValueError, "at most 32"):
            router_settings(args=["--log-level", "info"])
        for argument in ("x\ny", "\x1b[2J", "a" * 257):
            with self.subTest(argument=argument), self.assertRaisesRegex(ValueError, "printable"):
                router_settings(args=(argument,))
        for argument, reserved in (
            ("--kubernetes-lease", "--kubernetes-lease"),
            ("--kubernetes-lease=other", "--kubernetes-lease"),
            ("--kube", "--kubernetes-lease"),
            ("--lease-path", "--lease-path"),
            ("--lease-witness=/w", "--lease-witness"),
            ("--standby-of", "--standby-of"),
            ("--first-start-primary", "--first-start-primary"),
            ("--router-id", "--router-id"),
            ("--fleet=/etc/fleet.json", "--fleet"),
            ("--journal", "--journal"),
            ("--host", "--host"),
            ("--port", "--port"),
            ("--deployment-status=/other.json", "--deployment-status"),
        ):
            with self.subTest(argument=argument), self.assertRaisesRegex(ValueError, reserved):
                router_settings(args=(argument, "x"))
        for arguments in (
            ("--",),
            ("--lease-ttl", "6", "--", "-x"),
            ("--help",),
            ("--he",),
            ("-h",),
            ("--version",),
            ("--vers",),
            ("--log",),
            ("--lease-tl", "6"),
            ("-x",),
            ("--log-level", "-v"),
        ):
            with (
                self.subTest(arguments=arguments),
                self.assertRaisesRegex(ValueError, "no option the pair takes|the pair's own"),
            ):
                router_settings(args=arguments)
        router_settings(
            args=(
                "--lease-ttl",
                "6",
                "--lease-safety-margin=1",
                "--standby-max-handoff-age",
                "30",
                "--resume",
                "--shutdown-drain",
                "-0.5",
            )
        )

    def test_the_options_the_pair_takes_or_sets_are_every_narwhal_serve_option(self):
        from contextlib import redirect_stdout
        from io import StringIO

        from narwhal.cli import serve

        output = StringIO()
        with (
            patch.dict(os.environ, {"COLUMNS": "10000"}),
            redirect_stdout(output),
            self.assertRaises(SystemExit),
        ):
            serve(["--help"])
        offered = set(re.findall(r"(?<![\w-])(--[a-z][a-z-]*[a-z])", output.getvalue()))
        self.assertEqual(
            offered,
            {*objects.ROUTER_OPTIONS, *objects.ROUTER_SERVE_OPTIONS, "--help", "--version"},
        )
        self.assertFalse(set(objects.ROUTER_OPTIONS) & set(objects.ROUTER_SERVE_OPTIONS))

    def test_a_router_whose_volume_it_cannot_write_stops_with_the_fix(self):
        [container] = template(router_set())["containers"]
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        missing = Path(scratch.name) / "router-state"
        with (
            patch("os.getcwd", return_value=str(missing)),
            patch.dict(os.environ, {"NARWHAL_POD_NAME": "router-0"}),
            patch("os.execv") as execv,
            self.assertRaises(SystemExit) as stopped,
        ):
            exec(container["command"][3], {"__name__": "__main__"})
        execv.assert_not_called()
        message = str(stopped.exception.code)
        self.assertIn(f"the router volume {missing} is not writable by UID {os.getuid()}", message)
        self.assertIn("Delete this router's router-state PVC", message)
        if os.getuid() != 0:
            locked = Path(scratch.name) / "locked"
            locked.mkdir(mode=0o555)
            self.addCleanup(locked.chmod, 0o755)
            with (
                patch("os.getcwd", return_value=str(locked)),
                patch("os.execv") as execv,
                self.assertRaises(SystemExit),
            ):
                exec(container["command"][3], {"__name__": "__main__"})
            execv.assert_not_called()
            self.assertEqual(list(locked.iterdir()), [])

    def test_the_image_user_is_the_uid_the_routers_run_as(self):
        dockerfile = source_tree.checkout_file("Dockerfile").read_text()
        self.assertIn("groupadd --system --gid 10001 narwhal", dockerfile)
        self.assertIn("useradd --system --uid 10001 --gid 10001 --create-home narwhal", dockerfile)
        self.assertIn("\nUSER 10001:10001\n", dockerfile)
        defaults = fleet()
        self.assertEqual((defaults.run_as_user, defaults.run_as_group), (10001, 10001))

    def test_stopping_deletes_the_routers_and_keeps_their_volumes(self):
        live = [
            named(d["kind"], d["metadata"]["name"])
            for d in objects.routers(router_fleet(), router_settings())
        ]
        live.append(named("PersistentVolumeClaim", "router-state-router-0", owner=None))
        deletions = objects.prune(OWNER, [], live)
        self.assertEqual(
            [(d.kind, d.name) for d in deletions],
            [
                ("StatefulSet", "router"),
                ("Service", "routers"),
                ("ConfigMap", router_settings().fleet_map() + "-0"),
            ],
        )
        for deletion in deletions:
            self.assertEqual(deletion.options()["propagationPolicy"], "Background")
