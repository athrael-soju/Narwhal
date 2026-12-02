import copy
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes.controller.settings import Settings
from narwhal.deployment.launch_engine import kubernetes as launch_kubernetes
from narwhal.deployment.spec import release_manifest
from narwhal.deployment.spec.fleet_env import VolumePolicy
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.deployment.spec.fleet_resource import patterns
from narwhal.observability.stack.artifacts import stage_artifacts
from narwhal.observability.stack.chart_dashboard import chart_dashboard
from narwhal.observability.stack.make_targets import load_contract
from tests.deployment import chart_fixtures
from tests.deployment.chart_rendering import (
    CHART,
    CONTROLLER,
    LOAD_BALANCER,
    OBSERVABILITY,
    ROUTERS,
    SERVICES,
    Rendering,
    pod_templates,
    rules,
)
from tests.tools import needs_helm
from tools.maintenance import chart_live, fake_release

SIDECARS = [f"engine-{n}.engines.{chart_fixtures.NAMESPACE}.svc:{9000 + n}" for n in (1, 2)]


ENGINE_ACCOUNT = "fleet-engine"


POD_POLICY = f"{chart_fixtures.NAMESPACE}-narwhal"


@needs_helm
class ChartTests(Rendering, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.root = Path(cls.folder.name)
        cls.values = chart_fixtures.values()
        cls.documents = cls.render(cls.values)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def kinds(self, documents: list[dict] | None = None) -> set[tuple[str, str]]:
        return {(d["kind"], d["metadata"]["name"]) for d in documents or self.documents}

    def test_the_controller_owns_the_engines_gate_jobs_and_haproxy(self):
        kinds = {kind for kind, _ in self.kinds()}
        self.assertNotIn("Job", kinds)
        self.assertNotIn(("StatefulSet", "engine"), self.kinds())
        self.assertNotIn(("Deployment", "haproxy"), self.kinds())
        self.assertNotIn(("ConfigMap", "haproxy"), self.kinds())
        templates = {path.name for path in (CHART / "templates").iterdir()}
        self.assertFalse(templates & {"engines.yaml", "gates.yaml", "haproxy.yaml"})
        schema = json.loads((CHART / "values.schema.json").read_text())["properties"]
        self.assertFalse(set(schema) & {"engines", "gates", "placement"})
        for name in ("engines", "gates", "placement"):
            with self.subTest(name):
                result = self.helm({**self.values, name: {}})
                self.assertIn(f"additional properties '{name}' not allowed", result.stderr)

    def test_the_controller_runs_alone_as_a_non_root_user_with_a_read_only_root(self):
        deployment = self.find("Deployment", CONTROLLER)
        self.assertEqual(deployment["spec"]["replicas"], 1)
        self.assertEqual(deployment["spec"]["strategy"], {"type": "Recreate"})
        spec = deployment["spec"]["template"]["spec"]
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
        [container] = spec["containers"]
        self.assertNotIn("initContainers", spec)
        self.assertEqual(
            container["securityContext"],
            {
                "allowPrivilegeEscalation": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]},
            },
        )
        self.assertEqual(container["image"], self.values["images"]["narwhal"])
        mounts = {m["mountPath"]: m for m in container["volumeMounts"]}
        self.assertNotIn("readOnly", mounts["/narwhal-state"])
        self.assertTrue(mounts["/etc/narwhal"]["readOnly"])
        self.assertEqual(mounts["/tmp"]["name"], "tmp")
        values = copy.deepcopy(self.values)
        values["controller"] = {"runAsUser": 0, "runAsGroup": 0}
        self.assertIn("/controller/runAsUser", self.helm(values).stderr)
        values = copy.deepcopy(self.values)
        values["sidecarUser"] = 0
        self.assertIn("/sidecarUser", self.helm(values).stderr)
        for controller in (10001, 20000):
            values = copy.deepcopy(self.values)
            values["sidecarUser"] = 10001
            values["controller"] = {"runAsUser": controller, "runAsGroup": 10001}
            with self.subTest(controller=controller):
                self.assertIn(
                    "sidecarUser must differ from controller.runAsUser and from 10001",
                    self.helm(values).stderr,
                )
        values = copy.deepcopy(self.values)
        values["sidecarUser"] = 20000
        values["controller"] = {"runAsUser": 20000, "runAsGroup": 10001}
        self.assertIn("sidecarUser must differ", self.helm(values).stderr)

    def test_only_the_controller_container_mounts_a_token(self):
        for kind, name in self.kinds():
            if kind == "ServiceAccount":
                with self.subTest(account=name):
                    account = self.find(kind, name)
                    self.assertIs(account["automountServiceAccountToken"], False)
        tokens = []
        for workload, template in pod_templates(self.documents):
            spec = template["spec"]
            with self.subTest(workload):
                self.assertIs(spec["automountServiceAccountToken"], False)
            for volume in spec.get("volumes", []):
                sources = (volume.get("projected") or {}).get("sources", [])
                if any("serviceAccountToken" in source for source in sources):
                    tokens.append((workload, volume["name"], sources))
            mounted = [
                (container["name"], mount["name"])
                for container in [*spec.get("initContainers", []), *spec["containers"]]
                for mount in container.get("volumeMounts", [])
                if mount["mountPath"].startswith("/var/run/secrets")
            ]
            if workload == f"Deployment {CONTROLLER}":
                self.assertEqual(mounted, [("controller", "api")])
            else:
                self.assertEqual(mounted, [], workload)
        [(workload, volume, sources)] = tokens
        self.assertEqual((workload, volume), (f"Deployment {CONTROLLER}", "api"))
        self.assertEqual(
            sources[0], {"serviceAccountToken": {"path": "token", "expirationSeconds": 3600}}
        )
        self.assertEqual(
            sources[1]["configMap"],
            {"name": "kube-root-ca.crt", "items": [{"key": "ca.crt", "path": "ca.crt"}]},
        )
        spec = self.find("Deployment", CONTROLLER)["spec"]["template"]["spec"]
        self.assertEqual(spec["serviceAccountName"], CONTROLLER)

    def test_the_controller_reads_the_release_manifest_the_chart_carries(self):
        data = fake_release.encode(fake_release.document())
        values = {**chart_fixtures.values(), "releaseManifest": data.decode()}
        config = self.find_in(self.render(values), "ConfigMap", CONTROLLER)
        settings = json.loads(config["data"]["controller.json"])
        self.assertEqual(settings["releaseManifest"].encode(), data)
        Settings.of(settings)
        config = self.find_in(
            self.render(chart_fixtures.cluster_monitoring()), "ConfigMap", CONTROLLER
        )
        settings = json.loads(config["data"]["controller.json"])
        self.assertNotIn("prometheusImage", settings)
        self.assertNotIn("grafanaImage", settings)

    def test_the_controller_reads_the_charts_settings(self):
        values = copy.deepcopy(self.values)
        policy = {
            "modelVolumeSources": ["persistentVolumeClaim", "hostPath", "nfs", "csi"],
            "modelHostPathPrefixes": ["/srv/models"],
            "modelNfsServers": ["nfs.example.com"],
            "modelNfsPathPrefixes": ["/exports/models"],
            "modelCsiDrivers": ["csi.example.com"],
        }
        values.update(policy)
        values["runtimeClassNames"] = ["nvidia"]
        values["state"]["claimName"] = "fleet-state"
        documents = self.render(values)
        [config] = [
            d for d in documents if d["kind"] == "ConfigMap" and d["metadata"]["name"] == CONTROLLER
        ]
        settings = json.loads(config["data"]["controller.json"])
        self.assertEqual(
            settings,
            {
                "stateClaim": "fleet-state",
                "engineServiceAccount": ENGINE_ACCOUNT,
                "sidecarUser": 10002,
                **policy,
                "runtimeClassNames": ["nvidia"],
                "admissionPolicy": f"{chart_fixtures.NAMESPACE}-narwhal",
                "keyCheckPeriodSeconds": 900,
                "image": values["images"]["narwhal"],
                "hostImage": values["images"].get("host", ""),
                "haproxyImage": values["images"].get("haproxy", release_manifest.HAPROXY_IMAGE),
                "engineImages": values["images"].get("engines")
                or release_manifest.tested_engines(),
                "runAsUser": 10001,
                "runAsGroup": 10001,
                "fleet": "fleet",
                "releaseManifest": "",
                "prometheusImage": values["monitoring"]["prometheus"]["image"],
                "grafanaImage": values["monitoring"]["grafana"]["image"],
            },
        )
        self.assertEqual(Settings.of(settings).key_check_period, 900)
        self.assertEqual(Settings.of(settings).image, values["images"]["narwhal"])
        self.assertEqual(
            VolumePolicy.from_values(settings),
            VolumePolicy(
                ("persistentVolumeClaim", "hostPath", "nfs", "csi"),
                ("/srv/models",),
                ("nfs.example.com",),
                ("csi.example.com",),
                ("/exports/models",),
            ),
        )
        default = json.loads(self.find("ConfigMap", CONTROLLER)["data"]["controller.json"])
        self.assertEqual(VolumePolicy.from_values(default), VolumePolicy())

        [deployment] = [
            d
            for d in documents
            if d["kind"] == "Deployment" and d["metadata"]["name"] == CONTROLLER
        ]
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container["command"][-2:], ["--settings", "/etc/narwhal/controller.json"])
        claims = {
            v["persistentVolumeClaim"]["claimName"]
            for v in deployment["spec"]["template"]["spec"]["volumes"]
            if "persistentVolumeClaim" in v
        }
        self.assertEqual(claims, {"fleet-state"})
        annotation = f"{fleet_resource.GROUP}/config-sha256"

        def digest(document: dict) -> str:
            return document["spec"]["template"]["metadata"]["annotations"][annotation]

        self.assertNotEqual(digest(deployment), digest(self.find("Deployment", CONTROLLER)))

    def test_the_monitoring_images_default_to_the_release_s(self):
        values = copy.deepcopy(self.values)
        values["images"].pop("haproxy", None)
        values["monitoring"]["prometheus"].pop("image")
        values["monitoring"]["grafana"].pop("image")
        images = {
            d["metadata"]["name"]: d["spec"]["template"]["spec"]["containers"][0]["image"]
            for d in self.render(values)
            if d["kind"] == "Deployment" and d["metadata"]["name"] in ("prometheus", "grafana")
        }
        self.assertEqual(
            images,
            {
                "prometheus": release_manifest.UPSTREAM["prometheus"],
                "grafana": release_manifest.UPSTREAM["grafana"],
            },
        )
        [config] = [
            d
            for d in self.render(values)
            if d["kind"] == "ConfigMap" and d["metadata"]["name"] == CONTROLLER
        ]
        settings = json.loads(config["data"]["controller.json"])
        self.assertEqual(settings["haproxyImage"], release_manifest.HAPROXY_IMAGE)

    def test_the_deployment_status_names_the_fleet_label_of_its_series(self):
        for fleet in ("", "fleet-b"):
            with self.subTest(fleet=fleet):
                values = copy.deepcopy(self.values)
                values["monitoring"]["fleet"] = fleet
                documents = self.render(values)
                [config] = [
                    d
                    for d in documents
                    if d["kind"] == "ConfigMap" and d["metadata"]["name"] == CONTROLLER
                ]
                settings = Settings.of(json.loads(config["data"]["controller.json"]))
                [prometheus] = [
                    d
                    for d in documents
                    if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "prometheus"
                ]
                scrape = yaml.safe_load(prometheus["data"]["prometheus.yml"])
                [router] = [
                    j for j in scrape["scrape_configs"] if j["job_name"] == "narwhal-router"
                ]
                [label] = [r for r in router["relabel_configs"] if r.get("target_label") == "fleet"]
                self.assertEqual(settings.fleet, label["replacement"])
                self.assertEqual(settings.fleet, fleet or "fleet")

    def test_the_controllers_role_holds_only_the_verbs_it_uses(self):
        role = self.find("Role", CONTROLLER)
        self.assertEqual(rules(role), chart_live.CONTROLLER_RULES)
        granted = {(group, resource) for group, resource, _, _ in rules(role)}
        for group, resource in granted:
            self.assertNotIn("*", (group, resource))
            self.assertNotIn(resource, ("secrets", "pods/exec", "pods/attach", "serviceaccounts"))
            self.assertNotEqual(group, "rbac.authorization.k8s.io")
        fleet = {(r, v) for g, r, v, _ in rules(role) if g == fleet_resource.GROUP}
        self.assertEqual(
            {verb for resource, verb in fleet if resource == fleet_resource.PLURAL},
            {"get", "list", "watch"},
        )
        binding = self.find("RoleBinding", CONTROLLER)
        self.assertEqual(binding["roleRef"]["name"], CONTROLLER)
        self.assertEqual(
            binding["subjects"],
            [{"kind": "ServiceAccount", "name": CONTROLLER, "namespace": chart_fixtures.NAMESPACE}],
        )

    def test_the_controller_creates_secrets_and_reads_only_those_it_generates(self):
        role = self.find("Role", f"{CONTROLLER}-secrets")
        generated = [secret["name"] for secret in fleet_resource.GENERATED_SECRETS]
        self.assertEqual(
            rules(role),
            {("", "secrets", "create", "")} | {("", "secrets", "get", name) for name in generated},
        )
        self.assertEqual(rules(role), chart_live.SECRET_RULES)
        binding = self.find("RoleBinding", f"{CONTROLLER}-secrets")
        self.assertEqual(binding["roleRef"]["name"], f"{CONTROLLER}-secrets")
        self.assertEqual(
            binding["subjects"],
            [{"kind": "ServiceAccount", "name": CONTROLLER, "namespace": chart_fixtures.NAMESPACE}],
        )
        name = f"{chart_fixtures.NAMESPACE}-narwhal-secrets"
        [config] = [
            d
            for d in self.documents
            if d["kind"] == "ConfigMap" and d["metadata"]["name"] == CONTROLLER
        ]
        settings = Settings.of(json.loads(config["data"]["controller.json"]))
        self.assertEqual(settings.secret_policy, name)
        policy = self.find("ValidatingAdmissionPolicy", name)
        bound = self.find("ValidatingAdmissionPolicyBinding", name)["spec"]
        self.assertEqual((bound["policyName"], bound["validationActions"]), (name, ["Deny"]))
        self.assertEqual(
            bound["matchResources"]["namespaceSelector"]["matchLabels"],
            {"kubernetes.io/metadata.name": chart_fixtures.NAMESPACE},
        )
        reader = f"{chart_fixtures.NAMESPACE}-fleet-narwhal-secret-policy"
        self.assertEqual(
            rules(self.find("ClusterRole", reader)),
            chart_live.secret_policy_rules(chart_fixtures.NAMESPACE),
        )
        self.assertEqual(
            self.find("ClusterRoleBinding", reader)["subjects"],
            [{"kind": "ServiceAccount", "name": CONTROLLER, "namespace": chart_fixtures.NAMESPACE}],
        )
        spec = policy["spec"]
        self.assertEqual(spec["failurePolicy"], "Fail")
        account = f"system:serviceaccount:{chart_fixtures.NAMESPACE}:{CONTROLLER}"
        self.assertEqual(
            [c["expression"] for c in spec["matchConditions"]],
            [f"request.userInfo.username == '{account}'"],
        )
        checks = " ".join(v["expression"] for v in spec["validations"])
        for wanted in (
            json.dumps(generated, separators=(",", ":")),
            "object.type == 'Opaque'",
            "object.immutable",
            f"r.kind == '{fleet_resource.KIND}'",
        ):
            self.assertIn(wanted, checks)

    def test_the_cluster_role_reads_nodes_and_the_fleet_crd_only(self):
        name = f"{chart_fixtures.NAMESPACE}-fleet-narwhal-nodes"
        role = self.find("ClusterRole", name)
        self.assertEqual(rules(role), chart_live.cluster_rules(chart_fixtures.NAMESPACE))
        binding = self.find("ClusterRoleBinding", name)
        self.assertEqual(
            binding["roleRef"],
            {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": name},
        )
        self.assertEqual(
            binding["subjects"],
            [{"kind": "ServiceAccount", "name": CONTROLLER, "namespace": chart_fixtures.NAMESPACE}],
        )
        other = {(d["kind"], d["metadata"]["name"]) for d in self.render_in("other")}
        self.assertIn(("ClusterRole", "other-fleet-narwhal-nodes"), other)
        self.assertIn(("ValidatingAdmissionPolicy", "other-narwhal"), other)

    def test_the_fleet_editor_role_is_its_own_grant(self):
        role = self.find("Role", "fleet-fleet-editor")
        self.assertFalse(
            [key for key in role["metadata"].get("labels", {}) if "aggregate-to" in key]
        )
        self.assertEqual(
            {(group, resource) for group, resource, _, _ in rules(role)},
            {
                (fleet_resource.GROUP, fleet_resource.PLURAL),
                (fleet_resource.GROUP, f"{fleet_resource.PLURAL}/status"),
            },
        )
        bindings = [d for d in self.documents if d["kind"] in ("RoleBinding", "ClusterRoleBinding")]
        self.assertFalse([b for b in bindings if b["roleRef"]["name"] == "fleet-fleet-editor"])

    def test_the_engines_account_only_gets_pods(self):
        self.assertEqual(rules(self.find("Role", ENGINE_ACCOUNT)), {("", "pods", "get", "")})
        binding = self.find("RoleBinding", ENGINE_ACCOUNT)
        self.assertEqual(binding["subjects"][0]["name"], ENGINE_ACCOUNT)

    def test_the_routers_may_hold_only_their_own_lease(self):
        role = self.find("Role", "narwhal-router")
        self.assertEqual(
            role["rules"],
            [
                {
                    "apiGroups": ["coordination.k8s.io"],
                    "resources": ["leases"],
                    "resourceNames": ["narwhal-router"],
                    "verbs": ["get", "update"],
                },
            ],
        )
        # RBAC cannot limit create by name, so a router could take the controller's Lease name.
        lease = self.find("Lease", "narwhal-router")
        self.assertNotIn("spec", lease)
        # `helm uninstall` leaves it, as it leaves the state claim, so its epoch never goes back.
        self.assertEqual(lease["metadata"]["annotations"], {"helm.sh/resource-policy": "keep"})
        self.assertEqual(lease["metadata"]["labels"]["app.kubernetes.io/component"], "router")
        binding = self.find("RoleBinding", "narwhal-router")
        self.assertEqual(binding["roleRef"]["name"], "narwhal-router")
        self.assertEqual(
            binding["subjects"], [{"kind": "ServiceAccount", "name": "narwhal-router"}]
        )
        self.assertFalse(
            self.find("ServiceAccount", "narwhal-router")["automountServiceAccountToken"]
        )
        for document in self.documents:
            if document["kind"] == "Role" and document["metadata"]["name"] not in (
                "narwhal-router",
                CONTROLLER,
            ):
                self.assertNotIn("leases", json.dumps(document["rules"]))

    def test_the_state_claim_outlives_the_release(self):
        claim = self.find("PersistentVolumeClaim", "narwhal-state")
        self.assertEqual(claim["metadata"]["annotations"], {"helm.sh/resource-policy": "keep"})
        self.assertEqual(claim["spec"]["accessModes"], ["ReadWriteMany"])
        self.assertEqual(claim["spec"]["resources"]["requests"]["storage"], "10Gi")

    def test_the_chart_renders_no_fleet(self):
        self.assertNotIn(fleet_resource.KIND, {d["kind"] for d in self.documents})
        self.assertFalse((CHART / "templates" / "fleet.yaml").exists())
        result = self.helm({**self.values, "fleet": {}})
        self.assertIn("additional properties 'fleet' not allowed", result.stderr)

    def test_the_admission_policy_checks_the_namespaces_pods_and_workloads(self):
        name = f"{chart_fixtures.NAMESPACE}-narwhal"
        policy = self.find("ValidatingAdmissionPolicy", name)["spec"]
        self.assertEqual(policy["failurePolicy"], "Fail")
        matched = {
            (group, resource, tuple(rule["operations"]))
            for rule in policy["matchConstraints"]["resourceRules"]
            for group in rule["apiGroups"]
            for resource in rule["resources"]
        }
        operations = ("CREATE", "UPDATE")
        self.assertEqual(
            matched,
            {
                ("", "pods", operations),
                ("", "pods/ephemeralcontainers", operations),
                ("batch", "jobs", operations),
                ("apps", "statefulsets", operations),
                ("apps", "deployments", operations),
                ("apps", "replicasets", operations),
            },
        )
        # helm uninstall keeps both, so the policy outlives the controller and what it made.
        for kind in ("ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"):
            annotations = self.find(kind, name)["metadata"]["annotations"]
            self.assertEqual(annotations, {"helm.sh/resource-policy": "keep"})
        binding = self.find("ValidatingAdmissionPolicyBinding", name)["spec"]
        self.assertEqual(binding["policyName"], name)
        self.assertEqual(binding["validationActions"], ["Deny"])
        self.assertEqual(
            binding["matchResources"],
            {
                "namespaceSelector": {
                    "matchLabels": {"kubernetes.io/metadata.name": chart_fixtures.NAMESPACE}
                }
            },
        )

    def test_the_admission_policy_takes_the_controllers_rules(self):
        def policy(values: dict) -> tuple[dict, str]:
            [document] = [
                d
                for d in self.render(values)
                if d["kind"] == "ValidatingAdmissionPolicy" and d["metadata"]["name"] == POD_POLICY
            ]
            variables = {v["name"]: v["expression"] for v in document["spec"]["variables"]}
            return variables, "\n".join(v["expression"] for v in document["spec"]["validations"])

        variables, validations = policy(self.values)
        self.assertEqual(json.loads(variables["sources"]), ["persistentVolumeClaim"])
        for name in ("hostPathPrefixes", "nfsServers", "nfsPathPrefixes", "csiDrivers"):
            self.assertEqual(json.loads(variables[name]), [])
        values = copy.deepcopy(self.values)
        values.update(chart_live.POLICIES[1])
        values["modelHostPathPrefixes"] = ['/srv/it\'s "here"']
        variables, _ = policy(values)
        self.assertEqual(json.loads(variables["sources"]), values["modelVolumeSources"])
        self.assertEqual(json.loads(variables["hostPathPrefixes"]), values["modelHostPathPrefixes"])
        self.assertEqual(json.loads(variables["nfsServers"]), values["modelNfsServers"])
        self.assertEqual(json.loads(variables["nfsPathPrefixes"]), values["modelNfsPathPrefixes"])
        self.assertIn("variables.nfsPathPrefixes.exists(p,", validations)
        self.assertIn(f"v.nfs.path.matches(r'{patterns.NORMALISED}')", validations)
        self.assertEqual(json.loads(variables["csiDrivers"]), values["modelCsiDrivers"])
        for pattern in (
            patterns.HOST_PATH_REFUSED,
            patterns.NORMALISED,
            patterns.DOT_SEGMENT,
            patterns.DIGEST,
        ):
            self.assertIn(f"matches(r'{pattern}')", validations)
        self.assertIn(json.dumps(list(objects.HOST_NETWORK_KINDS)), variables["hostNetworkGate"])
        self.assertIn(f"'{fleet_resource.GATE_LABEL}'", variables["hostNetworkGate"])
        self.assertIn(json.dumps(list(objects.MODEL_WRITE_KINDS)), variables["modelWriter"])
        self.assertIn("variables.controlled", variables["modelWriter"])
        self.assertIn("variables.modelWriter || variables.containers.all(", validations)
        self.assertIn(f"v.name != '{objects.MODEL_VOLUME}'", validations)
        self.assertEqual(json.loads(variables["runtimeClasses"]), [])
        values["runtimeClassNames"] = ["nvidia"]
        variables, _ = policy(values)
        self.assertEqual(json.loads(variables["runtimeClasses"]), ["nvidia"])
        self.assertIn("variables.serviceAccount != '", validations)
        self.assertIn("v.persistentVolumeClaim.claimName == 'narwhal-state'", validations)
        self.assertIn("object.metadata.name == 'fleet-controller'", variables["controllerPath"])
        self.assertIn(f"variables.serviceAccount != '{objects.ROUTER_ACCOUNT}'", validations)
        self.assertIn(f"variables.ownerName == '{objects.ROUTER_SET}'", variables["routerPath"])
        self.assertTrue(chart_live.refused("fleet"))
        self.assertTrue(chart_live.workstation_refused("fleet"))
        for policy_values in chart_live.POLICIES:
            cases = chart_live.volume_cases(policy_values)
            self.assertEqual(len(cases), len(chart_live.MODEL_VOLUMES))

    def test_the_policy_trusts_a_label_only_from_the_controller_or_the_pods_maker(self):
        document = self.find("ValidatingAdmissionPolicy", POD_POLICY)
        variables = {v["name"]: v["expression"] for v in document["spec"]["variables"]}
        self.assertIn(
            f"variables.requester == 'system:serviceaccount:{chart_fixtures.NAMESPACE}:"
            f"{CONTROLLER}'",
            variables["trusted"],
        )
        self.assertIn("'system:serviceaccount:kube-system:'", variables["madeByOwner"])
        for kind, maker in chart_live.MAKERS.items():
            self.assertIn(f"'{kind}': '{maker}'", variables["makers"])
        self.assertIn("variables.madeByOwner ? variables.owner", variables["trusted"])
        self.assertEqual(variables["requester"], "request.userInfo.username")
        self.assertIn("variables.controlled", variables["engine"])
        self.assertIn("variables.controlled", variables["hostNetworkGate"])
        self.assertIn(
            "{'engine': ['StatefulSet'], 'router': ['StatefulSet'], 'gate': ['Job'],\n"
            " 'haproxy': ['Deployment', 'ReplicaSet']}",
            variables["kinds"],
        )
        peers = {
            peer["podSelector"]["matchLabels"]["app.kubernetes.io/component"]
            for peer in self.find("NetworkPolicy", "fleet-routers")["spec"]["ingress"][0]["from"]
        }
        self.assertEqual(peers - {"prometheus"}, {"gate", "haproxy", "router"})
        kinds = variables["kinds"]
        for component in peers - {"prometheus"}:
            self.assertIn(f"'{component}':", kinds)

    def test_only_the_controller_sets_the_annotations_its_pods_are_read_by(self):
        document = self.find("ValidatingAdmissionPolicy", POD_POLICY)
        variables = {v["name"]: v["expression"] for v in document["spec"]["variables"]}
        validations = document["spec"]["validations"]
        controller = f"system:serviceaccount:{chart_fixtures.NAMESPACE}:{CONTROLLER}"
        for annotation, name in (
            (launch_kubernetes.CHECKED_ANNOTATION, "CheckedLaunch"),
            (fleet_resource.ATTESTATION_PORT, "AttestationPort"),
        ):
            with self.subTest(annotation=annotation):
                new, old = name[0].lower() + name[1:], f"old{name}"
                self.assertIn(f"object.metadata.annotations['{annotation}']", variables[new])
                self.assertIn(f"oldObject.metadata.annotations['{annotation}']", variables[old])
                self.assertIn("request.operation == 'UPDATE'", variables[old])
                [rule] = [
                    v
                    for v in validations
                    if f"variables.{new} == variables.{old}" in v["expression"]
                ]
                self.assertIn("object.kind != 'Pod'", rule["expression"])
                self.assertIn(f"variables.requester == '{controller}'", rule["expression"])
                self.assertEqual(
                    rule["message"],
                    f"only the fleet controller sets an engine pod's {annotation} annotation",
                )
                self.assertEqual(rule["reason"], "Forbidden")

    def test_the_readme_states_the_secret_grant_the_chart_makes(self):
        role = self.find("Role", f"{CONTROLLER}-secrets")
        names = sorted(name for _, _, verb, name in rules(role) if verb == "get")
        named = " and ".join(f"`{n}`" for n in reversed(names))
        readme = (CHART / "README.md").read_text()
        self.assertIn("| `secrets` | create |", readme)
        self.assertIn(f"| `secrets` named {named} only | get |", readme)

    def test_a_pod_the_controller_made_stays_closed_to_ephemeral_containers(self):
        document = self.find("ValidatingAdmissionPolicy", POD_POLICY)
        validations = [v["expression"] for v in document["spec"]["validations"]]
        [relabel] = [v for v in validations if "variables.component == variables.oldComponent" in v]
        self.assertIn("!variables.podUpdate", relabel)
        self.assertIn("!(variables.oldComponent in variables.kinds)", relabel)
        [ephemeral] = [v for v in validations if "variables.ephemeralChanged" in v]
        self.assertIn("!variables.guarded", ephemeral)
        variables = {v["name"]: v["expression"] for v in document["spec"]["variables"]}
        guarded = variables["guarded"]
        accounts = [CONTROLLER, objects.ROUTER_ACCOUNT, ENGINE_ACCOUNT]
        self.assertIn(
            "variables.serviceAccount in [" + ", ".join(f"'{a}'" for a in accounts) + "]",
            guarded,
        )
        self.assertIn("variables.spec.hostNetwork", guarded)
        self.assertIn("size(variables.stateVolumes) > 0", guarded)
        self.assertIn("variables.oldComponent in variables.kinds", guarded)

    def test_an_update_that_keeps_a_workloads_template_passes_the_state_claim_rules(self):
        # The garbage collector removes a finalizer or an owner reference as itself.
        document = self.find("ValidatingAdmissionPolicy", POD_POLICY)
        variables = {v["name"]: v["expression"] for v in document["spec"]["variables"]}
        self.assertEqual(
            variables["workloadKept"], "variables.templateKept && object.kind != 'Pod'"
        )
        self.assertIn("object.spec.template == oldObject.spec.template", variables["templateKept"])
        rules = [
            v["expression"]
            for v in document["spec"]["validations"]
            if "mount the state claim" in v.get("message", "")
        ]
        self.assertEqual(len(rules), 2)
        for rule in rules:
            self.assertEqual(rule.split()[:2], ["variables.workloadKept", "||"], rule)

    def test_only_the_controller_and_the_installer_change_an_image_of_a_guarded_pod(self):
        document = self.find("ValidatingAdmissionPolicy", POD_POLICY)
        variables = {v["name"]: v["expression"] for v in document["spec"]["variables"]}
        for name, source in (("images", "object"), ("oldImages", "oldObject")):
            with self.subTest(variable=name):
                expression = variables[name]
                self.assertTrue(expression.startswith("variables.podUpdate"), expression)
                self.assertIn(f"{source}.spec.containers.map(c, has(c.image) ? c.image", expression)
                self.assertIn(
                    f"{source}.spec.initContainers.map(c, has(c.image) ? c.image", expression
                )
        controller = f"system:serviceaccount:{chart_fixtures.NAMESPACE}:{CONTROLLER}"
        [rule] = [
            v
            for v in document["spec"]["validations"]
            if "variables.images == variables.oldImages" in v["expression"]
        ]
        expression = rule["expression"]
        self.assertTrue(
            expression.startswith("!variables.podUpdate || !variables.guarded ||"), expression
        )
        self.assertIn(f"variables.requester == '{controller}'", expression)
        self.assertIn("variables.installer", expression)
        self.assertIn(chart_live.IMAGE, rule["message"])
        self.assertEqual(rule["reason"], "Forbidden")

    def test_helm_applies_no_workload_whose_label_the_policy_reserves(self):
        # Helm applies the chart's workloads as the installing user, whom the policy does not trust.
        document = self.find("ValidatingAdmissionPolicy", POD_POLICY)
        variables = {v["name"]: v["expression"] for v in document["spec"]["variables"]}
        reserved = set(re.findall(r"'([a-z-]+)': \[", variables["kinds"]))
        self.assertEqual(reserved, {"engine", "router", "gate", "haproxy"})
        for values in (
            self.values,
            chart_fixtures.direct_example(),
            chart_fixtures.gateway("inferencePool"),
        ):
            rendered = self.render(values)
            for workload, template in pod_templates(rendered):
                with self.subTest(workload):
                    labels = template["metadata"]["labels"]
                    self.assertNotIn(labels["app.kubernetes.io/component"], reserved)
            kinds = {(d["kind"], d["metadata"]["name"]) for d in rendered}
            self.assertNotIn(("StatefulSet", "router"), kinds)
            self.assertNotIn(("PersistentVolumeClaim", "narwhal-lease"), kinds)

    def test_only_an_engine_pods_checkpoint_step_adds_chown_and_fowner(self):
        document = self.find("ValidatingAdmissionPolicy", POD_POLICY)
        variables = {v["name"]: v["expression"] for v in document["spec"]["variables"]}
        self.assertIn("variables.engine &&", variables["checkpoint"])
        self.assertIn("initContainers.exists(c, c.name == 'checkpoint')", variables["checkpoint"])
        [rule] = [
            v["expression"]
            for v in document["spec"]["validations"]
            if "capabilities.add.all" in v["expression"]
        ]
        self.assertIn(
            "(a in ['CHOWN', 'FOWNER'] && c.name == 'checkpoint' && variables.checkpoint)", rule
        )
        self.assertIn("(a == 'IPC_LOCK' && variables.hostNetworkAllowed)", rule)

    def test_only_an_amd_gpu_engine_pod_runs_without_a_seccomp_filter(self):
        document = self.find("ValidatingAdmissionPolicy", POD_POLICY)
        variables = {v["name"]: v["expression"] for v in document["spec"]["variables"]}
        self.assertIn("variables.engine &&", variables["rocmEngine"])
        self.assertIn(
            f"k.startsWith('{launch_kubernetes.ROCM_RESOURCE_PREFIX}')", variables["rocmEngine"]
        )
        [rule] = [
            v["expression"]
            for v in document["spec"]["validations"]
            if "seccompProfile.type in" in v["expression"]
        ]
        self.assertTrue(rule.startswith("variables.rocmEngine || "), rule)

    def test_every_pod_the_chart_runs_passes_the_policy_s_seccomp_rule(self):
        for values in (
            self.values,
            chart_fixtures.direct_example(),
            chart_fixtures.gateway("inferencePool"),
        ):
            for workload, template in pod_templates(self.render(values)):
                with self.subTest(workload):
                    self.assertEqual(
                        template["spec"]["securityContext"]["seccompProfile"],
                        {"type": "RuntimeDefault"},
                    )

    def test_the_routers_admit_only_haproxy_gates_each_other_and_monitoring(self):
        policy = self.find("NetworkPolicy", "fleet-routers")["spec"]
        self.assertEqual(
            policy["podSelector"]["matchLabels"],
            {"app.kubernetes.io/name": "narwhal", "app.kubernetes.io/component": "router"},
        )
        self.assertEqual(policy["policyTypes"], ["Ingress"])
        [rule] = policy["ingress"]
        self.assertEqual(rule["ports"], [{"protocol": "TCP", "port": 8000}])
        peers = [
            p["podSelector"]["matchLabels"]["app.kubernetes.io/component"] for p in rule["from"]
        ]
        self.assertEqual(peers, ["haproxy", "gate", "router", "prometheus"])
        prometheus = self.find("Deployment", "prometheus")["spec"]["template"]["metadata"]
        self.assertLessEqual(
            rule["from"][3]["podSelector"]["matchLabels"].items(), prometheus["labels"].items()
        )
        values = copy.deepcopy(self.values)
        cluster = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "mon"}}}
        values["networkPolicy"] = {"enabled": True, "monitoring": [cluster]}
        [rendered] = [d for d in self.render(values) if d["kind"] == "NetworkPolicy"]
        self.assertEqual(rendered["spec"]["ingress"][0]["from"][-1], cluster)
        values["monitoring"] = {"enabled": False}
        [rendered] = [d for d in self.render(values) if d["kind"] == "NetworkPolicy"]
        components = [
            peer["podSelector"]["matchLabels"]["app.kubernetes.io/component"]
            for peer in rendered["spec"]["ingress"][0]["from"]
            if "podSelector" in peer
        ]
        self.assertEqual(components, ["haproxy", "gate", "router"])
        values["networkPolicy"] = {"enabled": False}
        self.assertNotIn("NetworkPolicy", {d["kind"] for d in self.render(values)})

    def test_only_the_controller_writes_the_state_volume(self):
        claim = self.values["state"]["claimName"]
        writers = []
        for workload, template in pod_templates(self.documents):
            spec = template["spec"]
            state = {
                volume["name"]
                for volume in spec["volumes"]
                if volume.get("persistentVolumeClaim", {}).get("claimName") == claim
            }
            writers += [
                workload
                for container in [*spec.get("initContainers", []), *spec["containers"]]
                for mount in container.get("volumeMounts", [])
                if mount["name"] in state and not mount.get("readOnly")
            ]
        self.assertEqual(writers, [f"Deployment {CONTROLLER}"])

    def test_incomplete_values_are_refused(self):
        def without(path: str) -> dict:
            values = copy.deepcopy(self.values)
            *parents, last = path.split(".")
            target = values
            for part in parents:
                target = target[part]
            del target[last]
            return values

        cases = {
            "narwhal": without("images.narwhal"),
            "/state/size": {**self.values, "state": {"claimName": "narwhal-state", "size": ""}},
            "/state/storageClassName": {
                **self.values,
                "state": {"claimName": "narwhal-state", "storageClassName": "", "size": "1Gi"},
            },
        }
        cases["/images/narwhal"] = {**self.values, "images": {"narwhal": "narwhal:0.13.0"}}
        for message, values in cases.items():
            with self.subTest(message):
                result = self.helm(values)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
        defaults = yaml.safe_load((CHART / "values.yaml").read_text())
        self.assertIn("/images/narwhal", self.helm(defaults).stderr)

    def sources(self, deployment: str, volume: str) -> list[dict]:
        """Return the ConfigMaps a Deployment's ConfigMap or projected volume holds."""
        spec = self.find("Deployment", deployment)["spec"]["template"]["spec"]
        [found] = [v for v in spec["volumes"] if v["name"] == volume]
        if "projected" in found:
            return [source["configMap"] for source in found["projected"]["sources"]]
        return [found["configMap"]]

    def mounted(self, deployment: str, volume: str) -> dict[str, str]:
        """Return the files the chart's ConfigMaps give a Deployment's volume, by path."""
        files = {}
        names = {d["metadata"]["name"] for d in self.documents if d["kind"] == "ConfigMap"}
        for source in self.sources(deployment, volume):
            if source["name"] not in names:
                self.assertIs(source.get("optional"), True, source["name"])
                continue
            data = self.find("ConfigMap", source["name"])["data"]
            items = source.get("items") or [{"key": key, "path": key} for key in data]
            files.update({item["path"]: data[item["key"]] for item in items})
        return files

    def test_monitoring_reads_the_files_make_observe_stages(self):
        self.maxDiff = None
        staged = self.root / "observe"
        contract = load_contract(
            [f"http://{router}" for router in ROUTERS],
            f"http://{LOAD_BALANCER}",
            sidecars=[f"http://{sidecar}" for sidecar in SIDECARS],
            fleet="fleet",
        )
        stage_artifacts(contract, root=staged)
        prometheus = staged / "prometheus"
        expected = {
            str(path.relative_to(prometheus)): path.read_text()
            for path in prometheus.rglob("*")
            if path.is_file()
        }
        from tests.deployment.fleet_objects import fleet

        sidecars = objects.sidecar_targets(fleet(), SIDECARS)
        self.assertEqual(
            expected.pop("targets/sidecars.json"), sidecars["data"][objects.SIDECAR_TARGETS_KEY]
        )
        self.assertEqual(self.mounted("prometheus", "config"), expected)
        [source] = [
            source
            for source in self.sources("prometheus", "config")
            if source["name"] == objects.SIDECAR_TARGETS
        ]
        self.assertEqual(
            source,
            {
                "name": objects.SIDECAR_TARGETS,
                "optional": True,
                "items": [{"key": objects.SIDECAR_TARGETS_KEY, "path": "targets/sidecars.json"}],
            },
        )
        provisioning = staged / "grafana-provisioning"
        expected = {
            str(path.relative_to(provisioning)): path.read_text()
            for path in provisioning.rglob("*")
            if path.is_file()
        }
        self.assertEqual(self.mounted("grafana", "provisioning"), expected)
        dashboard = json.loads((staged / "grafana-dashboards" / "narwhal.json").read_text())
        self.assertEqual(json.loads(chart_dashboard()), dashboard)
        [served] = self.mounted("grafana", "dashboards").values()
        self.assertEqual(served, chart_dashboard())

    def test_prometheus_scrapes_both_routers_and_each_engine_once(self):
        files = self.mounted("prometheus", "config")
        config = yaml.safe_load(files["prometheus.yml"])
        jobs = {job["job_name"]: job for job in config["scrape_configs"]}
        [routers] = jobs["narwhal-router"]["file_sd_configs"]
        [path] = routers["files"]
        self.assertEqual(
            json.loads(files[path.removeprefix("/etc/prometheus/")]), [{"targets": ROUTERS}]
        )
        [engines] = jobs["engines"]["http_sd_configs"]
        self.assertEqual(engines["url"], f"http://{LOAD_BALANCER}/narwhal/targets")
        [rules] = config["rule_files"]
        alerts = (OBSERVABILITY / "prometheus-alerts.yml").read_text()
        self.assertEqual(files[rules.removeprefix("/etc/prometheus/")], alerts)

    def test_prometheus_labels_the_fleet_and_sends_alerts(self):
        files = self.mounted("prometheus", "config")
        config = yaml.safe_load(files["prometheus.yml"])
        for job in config["scrape_configs"]:
            self.assertEqual(
                job["relabel_configs"], [{"target_label": "fleet", "replacement": "fleet"}]
            )
        jobs = {job["job_name"]: job for job in config["scrape_configs"]}
        [sidecars] = jobs["sidecars"]["file_sd_configs"]
        [path] = sidecars["files"]
        self.assertEqual(path, "/etc/prometheus/targets/sidecars.json")
        self.assertNotIn(path.removeprefix("/etc/prometheus/"), files)
        [manager] = config["alerting"]["alertmanagers"]
        self.assertEqual(manager["static_configs"], [{"targets": []}])
        values = copy.deepcopy(self.values)
        values["monitoring"]["fleet"] = "fleet-b"
        values["monitoring"]["alertmanagerUrl"] = "https://alertmanager.monitoring:9093/am"
        [configs] = [
            d
            for d in self.render(values)
            if d["kind"] == "ConfigMap" and "prometheus.yml" in d.get("data", {})
        ]
        config = yaml.safe_load(configs["data"]["prometheus.yml"])
        [manager] = config["alerting"]["alertmanagers"]
        self.assertEqual(
            (manager["scheme"], manager["path_prefix"], manager["static_configs"]),
            ("https", "/am", [{"targets": ["alertmanager.monitoring:9093"]}]),
        )
        self.assertEqual(
            config["scrape_configs"][0]["relabel_configs"][0]["replacement"], "fleet-b"
        )

    def test_prometheus_keeps_off_the_routers_nodes_unless_placed(self):
        spec = self.find("Deployment", "prometheus")["spec"]["template"]["spec"]
        [term] = spec["affinity"]["podAntiAffinity"][
            "preferredDuringSchedulingIgnoredDuringExecution"
        ]
        self.assertEqual(term["podAffinityTerm"]["topologyKey"], "kubernetes.io/hostname")
        self.assertEqual(
            term["podAffinityTerm"]["labelSelector"]["matchLabels"],
            objects.labels(objects.ROUTER),
        )
        self.assertNotIn("nodeSelector", spec)
        self.assertNotIn("tolerations", spec)
        values = copy.deepcopy(self.values)
        affinity = {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {}}}
        tolerations = [{"key": "monitoring", "operator": "Exists", "effect": "NoSchedule"}]
        values["monitoring"]["prometheus"].update(
            nodeSelector={"node-role.example.com/monitoring": "true"},
            tolerations=tolerations,
            affinity=affinity,
        )
        [placed] = [
            d["spec"]["template"]["spec"]
            for d in self.render(values)
            if d["kind"] == "Deployment" and d["metadata"]["name"] == "prometheus"
        ]
        self.assertEqual(placed["nodeSelector"], {"node-role.example.com/monitoring": "true"})
        self.assertEqual(placed["tolerations"], tolerations)
        self.assertEqual(placed["affinity"], affinity)

    def test_a_drain_takes_one_haproxy_pod_at_a_time(self):
        budget = self.find("PodDisruptionBudget", "fleet-haproxy")
        self.assertEqual(budget["spec"]["maxUnavailable"], 1)
        self.assertEqual(budget["spec"]["selector"]["matchLabels"], objects.labels(objects.HAPROXY))
        values = copy.deepcopy(self.values)
        values.setdefault("haproxy", {})["disruptionBudget"] = {"enabled": False}
        self.assertNotIn(("PodDisruptionBudget", "fleet-haproxy"), self.kinds(self.render(values)))

    def test_monitoring_runs_as_make_observe_configures_it(self):
        compose = yaml.safe_load((OBSERVABILITY / "compose.yml").read_text())["services"]
        [prometheus] = self.find("Deployment", "prometheus")["spec"]["template"]["spec"][
            "containers"
        ]
        listen = "--web.listen-address="
        self.assertEqual(
            [flag for flag in prometheus["args"] if not flag.startswith(listen)],
            [flag for flag in compose["prometheus"]["command"] if not flag.startswith(listen)],
        )
        [grafana] = self.find("Deployment", "grafana")["spec"]["template"]["spec"]["containers"]
        env = {item["name"]: item.get("value") for item in grafana["env"]}
        self.assertNotIn("GF_SECURITY_ALLOW_EMBEDDING", env)
        self.assertNotIn("GF_SECURITY_ALLOW_EMBEDDING", compose["grafana"]["environment"])
        self.assertEqual(env["NARWHAL_PROMETHEUS_URL"], f"http://prometheus.{SERVICES}:9090")
        admin = {
            item["name"]: item["valueFrom"]["secretKeyRef"]
            for item in grafana["env"]
            if "valueFrom" in item
        }
        self.assertEqual(
            admin,
            {
                "GF_SECURITY_ADMIN_USER": {"name": "grafana-admin", "key": "user"},
                "GF_SECURITY_ADMIN_PASSWORD": {"name": "grafana-admin", "key": "password"},
            },
        )

    def test_grafana_grants_no_anonymous_access_unless_a_value_enables_it(self):
        def env(values: dict) -> dict:
            [grafana] = [
                d
                for d in self.render(values)
                if d["kind"] == "Deployment" and d["metadata"]["name"] == "grafana"
            ]
            [container] = grafana["spec"]["template"]["spec"]["containers"]
            return {item["name"]: item.get("value") for item in container["env"]}

        default = env(self.values)
        self.assertEqual(default["GF_AUTH_ANONYMOUS_ENABLED"], "false")
        self.assertNotIn("GF_AUTH_ANONYMOUS_ORG_ROLE", default)
        values = copy.deepcopy(self.values)
        values["monitoring"]["grafana"]["anonymous"] = True
        compose = yaml.safe_load((OBSERVABILITY / "compose.yml").read_text())["services"]
        enabled = env(values)
        self.assertEqual(enabled["GF_AUTH_ANONYMOUS_ENABLED"], "true")
        role = "GF_AUTH_ANONYMOUS_ORG_ROLE"
        self.assertEqual(enabled[role], compose["grafana"]["environment"][role])

    def test_grafana_on_a_claim_takes_the_secrets_password_before_it_serves(self):
        spec = self.find("Deployment", "grafana")["spec"]["template"]["spec"]
        self.assertNotIn("initContainers", spec)
        values = copy.deepcopy(self.values)
        values["monitoring"]["grafana"]["storage"] = {"storageClassName": "local", "size": "1Gi"}
        documents = self.render(values)
        spec = self.find_in(documents, "Deployment", "grafana")["spec"]["template"]["spec"]
        [reset] = spec["initContainers"]
        [grafana] = spec["containers"]
        self.assertEqual(reset["image"], grafana["image"])
        mounts = grafana["volumeMounts"]
        [data] = [m["name"] for m in mounts if m["mountPath"] == "/var/lib/grafana"]
        self.assertEqual(
            {v["name"]: v.get("persistentVolumeClaim") for v in spec["volumes"]}[data],
            {"claimName": "grafana"},
        )
        self.assertEqual(reset["volumeMounts"], [{"name": data, "mountPath": "/var/lib/grafana"}])
        self.assertEqual(
            reset["env"], [e for e in grafana["env"] if e["name"].startswith("GF_SECURITY_ADMIN_")]
        )
        with tempfile.TemporaryDirectory() as folder:
            # A stand-in for the image's grafana binary records its arguments and standard input.
            stand_in = Path(folder) / "grafana"
            stand_in.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$0.args"\ncat > "$0.stdin"\n')
            stand_in.chmod(0o755)
            result = subprocess.run(
                reset["command"],
                env={
                    "PATH": f"{folder}:/usr/bin:/bin",
                    "GF_SECURITY_ADMIN_PASSWORD": "password-from-the-secret",
                    "GF_PATHS_HOME": "/usr/share/grafana",
                    "GF_PATHS_CONFIG": "/etc/grafana/grafana.ini",
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                Path(f"{stand_in}.args").read_text().splitlines(),
                [
                    "cli",
                    "--homepath",
                    "/usr/share/grafana",
                    "--config",
                    "/etc/grafana/grafana.ini",
                    "admin",
                    "reset-admin-password",
                    "--password-from-stdin",
                ],
            )
            self.assertEqual(Path(f"{stand_in}.stdin").read_text(), "password-from-the-secret\n")

    def test_monitoring_values(self):
        disabled = copy.deepcopy(self.values)
        disabled["monitoring"] = {"enabled": False}
        kinds = {(d["kind"], d["metadata"]["name"]) for d in self.render(disabled)}
        self.assertNotIn(("Deployment", "prometheus"), kinds)
        self.assertNotIn(("Deployment", "grafana"), kinds)
        claims = {
            d["metadata"]["name"] for d in self.documents if d["kind"] == "PersistentVolumeClaim"
        }
        self.assertIn("prometheus", claims)
        self.assertNotIn("grafana", claims)
        cases = {
            "image": ("prometheus", "image", ""),
            "passwordKey": ("grafana", "admin", {"secretName": "site-grafana", "userKey": "u"}),
            "additional properties 'dashboard' not allowed": ("grafana", "dashboard", "{}"),
            "@sha256": ("grafana", "image", "grafana/grafana:13.3.2"),
        }
        for message, (part, field, value) in cases.items():
            with self.subTest(message):
                values = copy.deepcopy(self.values)
                if value is None:
                    values["monitoring"][part].pop(field)
                else:
                    values["monitoring"][part][field] = value
                result = self.helm(values)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)


if __name__ == "__main__":
    unittest.main()
