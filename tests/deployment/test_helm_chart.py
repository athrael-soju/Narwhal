"""Tests of the Helm chart.

The chart gives the fleet controller only the access it uses, adds the admission policy that bounds
what a fleet can run, and leaves the rest to the chart. The engine StatefulSet the controller builds
runs the pod each plan rendered.

The tests that render the chart need helm: HELM naming it, `helm` on PATH, or the one `make
chart-tools` installs. They skip without it.
"""

import copy
import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from narwhal.backends import load as load_backend
from narwhal.deployment import direct_engine_set, fleet_resource, release_manifest
from narwhal.deployment import kubernetes_objects as objects
from narwhal.deployment.direct_start import DirectEngine
from narwhal.deployment.fleet_resource import VolumePolicy
from narwhal.deployment.kubernetes_controller import Settings
from narwhal.deployment.launch_engine import engine_set
from narwhal.deployment.launch_engine import kubernetes as launch_kubernetes
from narwhal.deployment.launch_engine.kubernetes import MANIFESTS
from narwhal.observability.stack.artifacts import stage_artifacts
from narwhal.observability.stack.chart_dashboard import chart_dashboard
from narwhal.observability.stack.make_targets import load_contract
from tests.deployment import chart_fixtures, chart_live, test_release_manifest
from tests.deployment.pod_fixtures import NODE, POD_IP, POD_UID, SECRET_VALUE, expand
from tools.maintenance import release_artifacts

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "narwhal"
# `make chart-tools` installs the pinned helm in local/bin.
LOCAL_HELM = ROOT / "local" / "bin" / "helm"
HELM = (
    os.environ.get("HELM")
    or shutil.which("helm")
    or (str(LOCAL_HELM) if LOCAL_HELM.is_file() else None)
)
# What the engine image's own environment holds before the pod's variables.
IMAGE_ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/root"}
OBSERVABILITY = ROOT / "src" / "narwhal" / "observability" / "stack"
SERVICES = f"{chart_fixtures.NAMESPACE}.svc.cluster.local"
ROUTERS = [f"router-{n}.routers.{SERVICES}:8000" for n in (0, 1)]
LOAD_BALANCER = f"haproxy.{SERVICES}:8000"
SIDECAR = "attestation"
# The engines' sidecars, as the controller lists them for the chart's Prometheus.
SIDECARS = [f"engine-{n}.engines.{chart_fixtures.NAMESPACE}.svc:{9000 + n}" for n in (1, 2)]
# The release the tests install, and the accounts the chart names after it.
CONTROLLER = "fleet-controller"
ENGINE_ACCOUNT = "fleet-engine"
# The namespace's admission policy for pods and workloads. The Secret policy is separate.
POD_POLICY = f"{chart_fixtures.NAMESPACE}-narwhal"


def field(path: str, role: str) -> str:
    return {
        "status.podIP": POD_IP,
        "metadata.uid": POD_UID,
        "spec.nodeName": NODE,
        "metadata.name": role,
    }[path]


def defined(container: dict, role: str) -> dict[str, str]:
    """Return a container's variables as the kubelet sets them, in their order."""
    values: dict[str, str] = {}
    for item in container.get("env", []):
        if "valueFrom" in item:
            source = item["valueFrom"]
            value = (
                field(source["fieldRef"]["fieldPath"], role)
                if "fieldRef" in source
                else SECRET_VALUE
            )
        else:
            value = expand(item["value"], values)
        values[item["name"]] = value
    return values


def started(container: dict, role: str, specs: Path | None) -> tuple[list[str], dict]:
    """Return the argv and environment of the process a container ends up running.

    A step container of the chart runs the launcher, which replaces itself with its role's command.
    `specs` holds the role's spec files there.
    """
    variables = defined(container, role)
    argv = [expand(part, variables) for part in container["command"]]
    environment = {**IMAGE_ENV, **variables}
    if argv[4:5] == [engine_set.LAUNCHER]:
        assert specs is not None
        launched: list[tuple[list[str], dict]] = []
        namespace: dict = {}
        exec(engine_set.LAUNCHER_DEFINITIONS, namespace)
        namespace["launch"](
            str(specs),
            json.loads(argv[6]),
            argv[7],
            dict(environment),
            lambda path, args, env: launched.append((args, env)),
        )
        [(argv, environment)] = launched
    return argv, environment


def mounts(spec: dict, container: dict, maps: dict[str, dict], role: str) -> dict:
    """Each mount path's source, subpath and access, with the role's ConfigMap files resolved."""
    volumes = {volume["name"]: volume for volume in spec["volumes"]}
    found = {}
    for mount in container["volumeMounts"]:
        if mount["name"] == engine_set.SPEC_VOLUME:
            continue
        volume = {k: v for k, v in volumes[mount["name"]].items() if k != "name"}
        subpath = expand(mount.get("subPathExpr", ""), {engine_set.ROLE_ENV: role})
        if "configMap" in volume:
            source: object = maps[volume["configMap"]["name"]]["data"]
        elif "projected" in volume and all(
            "configMap" in item for item in volume["projected"]["sources"]
        ):
            files = {}
            for item in volume["projected"]["sources"]:
                data = maps[item["configMap"]["name"]]["data"]
                for entry in item["configMap"]["items"]:
                    directory, _, name = entry["path"].partition("/")
                    if directory == subpath:
                        files[name] = data[entry["key"]]
            source, subpath = files, ""
        else:
            source = volume
        found[mount["mountPath"]] = (source, subpath, bool(mount.get("readOnly")))
    return found


def containers(spec: dict) -> dict[str, dict]:
    return {c["name"]: c for c in [*spec["initContainers"], *spec["containers"]]}


class Comparison:
    """Compare the pod a plan rendered with the chart's pod for the same role."""

    def __init__(self, case: unittest.TestCase, folder: Path) -> None:
        self.case = case
        self.folder = folder

    def specs(self, maps: dict[str, dict], role: str) -> Path:
        directory = self.folder / f"spec-{role}-{len(list(self.folder.iterdir()))}"
        directory.mkdir()
        [spec] = [m for name, m in maps.items() if name.startswith(f"narwhal-spec-{role}-")]
        for name, text in spec["data"].items():
            (directory / name).write_text(text)
        return directory

    def same(self, run: Path, template: dict, chart_maps: dict[str, dict]) -> None:
        manifests = json.loads((run / MANIFESTS).read_text())
        role = json.loads((run / "launch.json").read_text())["role"]
        rendered = manifests["podSpec"]
        rendered_maps = {item["metadata"]["name"]: item for item in manifests["configMaps"]}
        specs = self.specs(chart_maps, role)
        ignored = {"initContainers", "containers", "volumes"}
        self.case.assertEqual(
            {k: v for k, v in template.items() if k not in ignored},
            {k: v for k, v in rendered.items() if k not in ignored},
        )
        ours, theirs = containers(template), containers(rendered)
        self.case.assertEqual(list(ours), list(theirs))
        for name, container in theirs.items():
            with self.case.subTest(role=role, container=name):
                chart = ours[name]
                argv, environment = started(chart, role, specs)
                expected_argv, expected_environment = started(container, role, None)
                if name == SIDECAR:
                    environment.pop(engine_set.ROLE_ENV)
                self.case.assertEqual(argv, expected_argv)
                self.case.assertEqual(environment, expected_environment)
                self.case.assertEqual(
                    mounts(template, chart, chart_maps, role),
                    mounts(rendered, container, rendered_maps, role),
                )
                skip = {"command", "env", "volumeMounts", "ports"}
                self.case.assertEqual(
                    {k: v for k, v in chart.items() if k not in skip},
                    {k: v for k, v in container.items() if k not in skip},
                )
        names = {volume["name"] for volume in template["volumes"]}
        self.case.assertEqual(
            names - {engine_set.SPEC_VOLUME}, {volume["name"] for volume in rendered["volumes"]}
        )


def filled(engines: dict) -> dict:
    """Return the generator's pod template with the chart's image, limits and model volume."""
    spec = copy.deepcopy(engines["podTemplate"])
    limits = {engines["gpuResource"]: str(engines["gpus"]), engines["rdmaResource"]: "1"}
    for container in [*spec["initContainers"], *spec["containers"]]:
        if container.get("image", "") is None:
            container["image"] = engines["image"]
        if "resources" in container and container["resources"] is None:
            container["resources"] = {"limits": limits}
    for volume in spec["volumes"]:
        if volume["name"] == engine_set.MODEL_VOLUME:
            volume.update(engines["modelVolume"])
    return spec


class EngineSetTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()

    def test_each_role_runs_the_pod_its_plan_rendered(self):
        for backend in ("vllm", "sglang", "trtllm"):
            with self.subTest(backend=backend):
                runs, document = chart_fixtures.example(self.root / backend, 3, backend)
                engines = document["engines"]
                self.assertEqual(engines["count"], 3)
                maps = {item["metadata"]["name"]: item for item in engines["configMaps"]}
                for run in runs:
                    Comparison(self, self.scratch).same(run, filled(engines), maps)

    def test_the_launcher_refuses_a_changed_spec_file(self):
        _, document = chart_fixtures.example(self.root, 1)
        engines = document["engines"]
        maps = {item["metadata"]["name"]: item for item in engines["configMaps"]}
        specs = Comparison(self, self.scratch).specs(maps, "engine-1")
        engine = containers(filled(engines))["engine"]
        spec = json.loads((specs / "engine.json").read_text())
        spec["command"].append("--enforce-eager")
        (specs / "engine.json").write_text(json.dumps(spec))
        with self.assertRaisesRegex(SystemExit, "differs from the SHA-256 pinned for engine-1"):
            started(engine, "engine-1", specs)

    def test_plans_must_fit_one_statefulset(self):
        first = chart_fixtures.prepare_role(self.root / "a", 1)
        image = "registry.example/other@sha256:" + "f" * 64
        cases = {
            "engine image": [
                first,
                chart_fixtures.prepare_role(self.root / "b", 2, NARWHAL_ENGINE_IMAGE=image),
            ],
            "engine-1 onwards": [chart_fixtures.prepare_role(self.root / "c", 2)],
            "headless Service": [
                chart_fixtures.prepare_role(
                    self.root / "d",
                    1,
                    NARWHAL_NODE_1_URL="http://192.0.2.11:8000",
                )
            ],
            "beyond its role": [
                first,
                chart_fixtures.prepare_role(
                    self.root / "e", 2, NARWHAL_KUBERNETES_RUNTIME_CLASS="other-runtime"
                ),
            ],
        }
        for message, runs in cases.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                engine_set.statefulset_values(runs)

    def test_the_chart_follows_the_release_version(self):
        chart = yaml.safe_load((CHART / "Chart.yaml").read_text())
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
        self.assertEqual(chart["version"], project["version"])
        self.assertEqual(chart["appVersion"], project["version"])


class Rendering:
    """Render the chart with helm, from values given on helm's standard input."""

    root: Path
    documents: list[dict]

    @classmethod
    def helm(cls, values: dict, *, namespace: str = chart_fixtures.NAMESPACE):
        assert HELM is not None
        return subprocess.run(
            [HELM, "template", "fleet", str(CHART), "--namespace", namespace, "-f", "-"],
            input=json.dumps(values),
            capture_output=True,
            text=True,
            check=False,
        )

    @classmethod
    def render(cls, values: dict, *, namespace: str = chart_fixtures.NAMESPACE) -> list[dict]:
        result = cls.helm(values, namespace=namespace)
        if result.returncode:
            raise AssertionError(result.stderr)
        return [document for document in yaml.safe_load_all(result.stdout) if document]

    def render_in(self, namespace: str) -> list[dict]:
        return self.render(self.values, namespace=namespace)

    def find(self, kind: str, name: str) -> dict:
        [document] = [
            d for d in self.documents if d["kind"] == kind and d["metadata"]["name"] == name
        ]
        return document

    @staticmethod
    def find_in(documents: list[dict], kind: str, name: str) -> dict:
        [document] = [d for d in documents if d["kind"] == kind and d["metadata"]["name"] == name]
        return document


def rules(role: dict) -> set[tuple[str, str, str, str]]:
    """Return a Role's grants, one (API group, resource, verb, resource name or "") each."""
    found = set()
    for rule in role["rules"]:
        for group in rule["apiGroups"]:
            for resource in rule["resources"]:
                for verb in rule["verbs"]:
                    for name in rule.get("resourceNames") or [""]:
                        found.add((group, resource, verb, name))
    return found


def pod_templates(documents: list[dict]) -> list[tuple[str, dict]]:
    return [
        (f"{document['kind']} {document['metadata']['name']}", document["spec"]["template"])
        for document in documents
        if document["kind"] in ("StatefulSet", "Deployment", "Job")
    ]


@unittest.skipUnless(HELM, "helm is not installed")
class ChartTests(Rendering, unittest.TestCase):
    """A release that installs a fleet with monitoring.

    It covers the controller, its RBAC and the admission policy, and what stays in the chart.
    """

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
        # The engines' attestation sidecars run as a non-root user of their own.
        values = copy.deepcopy(self.values)
        values["sidecarUser"] = 0
        self.assertIn("/sidecarUser", self.helm(values).stderr)
        # Not the controller's user, which its gate Jobs run as: they would read the
        # sidecar's private files. Its group is the one the sidecar shares its evidence with.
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
        data = test_release_manifest.encode(test_release_manifest.document())
        values = {**chart_fixtures.values(), "releaseManifest": data.decode()}
        config = self.find_in(self.render(values), "ConfigMap", CONTROLLER)
        settings = json.loads(config["data"]["controller.json"])
        # Byte for byte, so its SHA-256 is the one spec.release pins.
        self.assertEqual(settings["releaseManifest"].encode(), data)
        Settings.of(settings)
        # With the cluster's Prometheus and Grafana, the chart runs neither image.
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
                # Export Jobs run the controller's own image, user and group.
                "image": values["images"]["narwhal"],
                # The release's images for a fleet that names none.
                "hostImage": values["images"].get("host", ""),
                "haproxyImage": values["images"].get("haproxy", release_manifest.HAPROXY_IMAGE),
                # Each backend's tested engine image, which the chart's values pin, for a fleet
                # that names no engine image.
                "engineImages": values["images"].get("engines")
                or release_manifest.tested_engines(),
                "runAsUser": 10001,
                "runAsGroup": 10001,
                "fleet": "fleet",
                # The manifest a fleet's spec.release pins, and the chart's own monitoring
                # images, which that manifest must name.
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
        # A changed setting restarts the controller.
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
        # The controller names the fleet in the status the routers export by the label the
        # chart's Prometheus gives every router series, the release name by default.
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
        # Only status is written on the fleet.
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
        # The policy the controller checks before it generates a Secret, bound to the
        # namespace and denying, as the controller's Settings name it.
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
        # Two releases of one name in two namespaces get two cluster roles.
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
        # The chart makes the Lease, so the routers need no create right. RBAC cannot limit create
        # by name. A router that could create any Lease could take the controller's name while that
        # Lease is missing.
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
        # No other Role in the release mentions Leases but the controller's own.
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
        # An NFS export lies in a listed directory, by the controller's own path rules.
        self.assertIn("variables.nfsPathPrefixes.exists(p,", validations)
        self.assertIn(f"v.nfs.path.matches(r'{fleet_resource._NORMALISED}')", validations)
        self.assertEqual(json.loads(variables["csiDrivers"]), values["modelCsiDrivers"])
        # The rules the controller applies, written into the CEL as raw strings.
        for pattern in (
            fleet_resource.HOST_PATH_REFUSED,
            fleet_resource._NORMALISED,
            fleet_resource._DOT_SEGMENT,
            fleet_resource._DIGEST,
        ):
            self.assertIn(f"matches(r'{pattern}')", validations)
        self.assertIn(json.dumps(list(objects.HOST_NETWORK_KINDS)), variables["hostNetworkGate"])
        self.assertIn(f"'{fleet_resource.GATE_LABEL}'", variables["hostNetworkGate"])
        # Only the controller's model-fetch gate writes the model volume.
        self.assertIn(json.dumps(list(objects.MODEL_WRITE_KINDS)), variables["modelWriter"])
        self.assertIn("variables.controlled", variables["modelWriter"])
        self.assertIn("variables.modelWriter || variables.containers.all(", validations)
        self.assertIn(f"v.name != '{objects.MODEL_VOLUME}'", validations)
        self.assertEqual(json.loads(variables["runtimeClasses"]), [])
        values["runtimeClassNames"] = ["nvidia"]
        variables, _ = policy(values)
        self.assertEqual(json.loads(variables["runtimeClasses"]), ["nvidia"])
        # Only the controller's own Deployment runs as its ServiceAccount, and only the
        # controller's workloads mount the state claim.
        self.assertIn("variables.serviceAccount != '", validations)
        self.assertIn("v.persistentVolumeClaim.claimName == 'narwhal-state'", validations)
        self.assertIn("object.metadata.name == 'fleet-controller'", variables["controllerPath"])
        # Only the controller's router StatefulSet and its pods run as the routers' account.
        self.assertIn(f"variables.serviceAccount != '{objects.ROUTER_ACCOUNT}'", validations)
        self.assertIn(f"variables.ownerName == '{objects.ROUTER_SET}'", variables["routerPath"])
        # Every case the live check sends is one a fleet's objects or a refusal covers.
        self.assertTrue(chart_live.refused("fleet"))
        self.assertTrue(chart_live.workstation_refused("fleet"))
        for policy_values in chart_live.POLICIES:
            cases = chart_live.volume_cases(policy_values)
            self.assertEqual(len(cases), len(chart_live.MODEL_VOLUMES))

    def test_the_policy_trusts_a_label_only_from_the_controller_or_the_pods_maker(self):
        document = self.find("ValidatingAdmissionPolicy", POD_POLICY)
        variables = {v["name"]: v["expression"] for v in document["spec"]["variables"]}
        # A workload is the controller's when its ServiceAccount sends it.
        self.assertIn(
            f"variables.requester == 'system:serviceaccount:{chart_fixtures.NAMESPACE}:"
            f"{CONTROLLER}'",
            variables["trusted"],
        )
        # A pod is a workload's when that workload's Kubernetes controller sends it.
        self.assertIn("'system:serviceaccount:kube-system:'", variables["madeByOwner"])
        for kind, maker in chart_live.MAKERS.items():
            self.assertIn(f"'{kind}': '{maker}'", variables["makers"])
        self.assertIn("variables.madeByOwner ? variables.owner", variables["trusted"])
        self.assertEqual(variables["requester"], "request.userInfo.username")
        # The exemptions and the NetworkPolicy's peer labels need a trusted sender.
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
        # Every peer label but Prometheus's, which the chart's own Deployment carries.
        self.assertEqual(peers - {"prometheus"}, {"gate", "haproxy", "router"})
        kinds = variables["kinds"]
        for component in peers - {"prometheus"}:
            self.assertIn(f"'{component}':", kinds)

    def test_only_the_controller_sets_the_annotations_its_pods_are_read_by(self):
        # The cluster's Prometheus scrapes each engine pod's sidecar at the port its
        # attestation-port annotation names, on a node's host network. The sidecar waits for the
        # checked-launch annotation. The policy reserves both annotations.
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
        # The Role always grants the controller create, and get on the two fleet Secrets. The grant
        # does not depend on Grafana taking the generated login.
        role = self.find("Role", f"{CONTROLLER}-secrets")
        names = sorted(name for _, _, verb, name in rules(role) if verb == "get")
        named = " and ".join(f"`{n}`" for n in reversed(names))
        readme = (CHART / "README.md").read_text()
        self.assertIn("| `secrets` | create |", readme)
        self.assertIn(f"| `secrets` named {named} only | get |", readme)

    def test_a_pod_the_controller_made_stays_closed_to_ephemeral_containers(self):
        document = self.find("ValidatingAdmissionPolicy", POD_POLICY)
        validations = [v["expression"] for v in document["spec"]["validations"]]
        # Taking a pod's component label off, or changing it, would otherwise leave the
        # ephemeral rule nothing to recognise the pod by.
        [relabel] = [v for v in validations if "variables.component == variables.oldComponent" in v]
        self.assertIn("!variables.podUpdate", relabel)
        self.assertIn("!(variables.oldComponent in variables.kinds)", relabel)
        # The ephemeral rule also reads fields no update changes: the routers' token renews
        # the router Lease, and an engine pod is on the host network.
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
        # The garbage collector removes a finalizer or an owner reference from the controller's
        # Deployment and its ReplicaSets as itself. Their templates mount the state claim's root.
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
        # An update may change the image of a pod's containers and init containers. On a pod the
        # ephemeral rule closes, only the controller and the chart's installer may change one.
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
        # A chart workload with a reserved label would fail every install and upgrade.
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
            # The controller runs the routers, and their lease is a Kubernetes Lease.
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
        # Without the chart's Prometheus, no pod label it cannot reserve reaches the routers.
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
        # The checkout's chart names no Narwhal image, which only the release stamps.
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
        """Return the files the chart's ConfigMaps give a Deployment's volume, by their path there.

        A ConfigMap the chart does not render must be optional.
        """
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
            # The chart labels the series with the release name unless monitoring.fleet is set.
            fleet="fleet",
        )
        stage_artifacts(contract, root=staged)
        prometheus = staged / "prometheus"
        expected = {
            str(path.relative_to(prometheus)): path.read_text()
            for path in prometheus.rglob("*")
            if path.is_file()
        }
        # The sidecars' file comes from the ConfigMap the controller writes.
        from tests.deployment.test_kubernetes_objects import fleet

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
        # The chart's dashboard is the one make observe stages.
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
        # The active router serves the engine targets through the load balancer, so a pair
        # lists each engine once.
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
        # The sidecars' file is the controller's, which lists none before discover passes.
        jobs = {job["job_name"]: job for job in config["scrape_configs"]}
        [sidecars] = jobs["sidecars"]["file_sd_configs"]
        [path] = sidecars["files"]
        self.assertEqual(path, "/etc/prometheus/targets/sidecars.json")
        self.assertNotIn(path.removeprefix("/etc/prometheus/"), files)
        # No Alertmanager by default: alerts show on the Prometheus alerts page only.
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
        # A node lost with the active router takes the chart's Prometheus too, so the alerts about
        # the loss come only after Prometheus moves.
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
        # It selects the pods of the controller's HAProxy Deployment, which carry these labels.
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
        # Nothing embeds the dashboards in frames, so neither Grafana allows it.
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
        # The Compose stack takes the same role when its start enables anonymous access.
        role = "GF_AUTH_ANONYMOUS_ORG_ROLE"
        self.assertEqual(enabled[role], compose["grafana"]["environment"][role])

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


@unittest.skipUnless(HELM, "helm is not installed")
class DefaultsTests(Rendering, unittest.TestCase):
    """The released chart with no values file.

    Only the release's stamps of the Narwhal and narwhal-host images are set on the chart's
    defaults.
    """

    @classmethod
    def setUpClass(cls):
        cls.values = chart_fixtures.defaults()
        cls.documents = cls.render(cls.values)

    def settings(self, documents: list[dict] | None = None) -> dict:
        [config] = [
            d
            for d in documents or self.documents
            if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "fleet-controller"
        ]
        return json.loads(config["data"]["controller.json"])

    def secret_rules(self, documents: list[dict] | None = None) -> set:
        [role] = [
            d
            for d in documents or self.documents
            if d["kind"] == "Role" and d["metadata"]["name"] == CONTROLLER
        ]
        return {grant for grant in rules(role) if grant[1] == "secrets"}

    def test_the_chart_lints_with_no_values_beyond_the_release_stamps(self):
        assert HELM is not None
        with tempfile.TemporaryDirectory() as folder:
            chart = Path(folder) / "narwhal"
            shutil.copytree(CHART, chart)
            values = chart / "values.yaml"
            values.write_text(
                release_artifacts.stamp_values(
                    values.read_text(),
                    {("images", k): v for k, v in self.values["images"].items()},
                )
            )
            result = subprocess.run(
                [HELM, "lint", "--strict", str(chart), "--namespace", "example"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rendered = subprocess.run(
                [HELM, "template", "fleet", str(chart), "--namespace", chart_fixtures.NAMESPACE],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        self.assertEqual([d for d in yaml.safe_load_all(rendered) if d], self.documents)

    def test_the_state_claim_takes_the_default_storage_class_at_its_stated_size(self):
        claim = self.find("PersistentVolumeClaim", "narwhal-state")
        self.assertNotIn("storageClassName", claim["spec"])
        self.assertEqual(claim["spec"]["accessModes"], ["ReadWriteMany"])
        self.assertEqual(claim["spec"]["resources"]["requests"]["storage"], "200Gi")
        values = copy.deepcopy(self.values)
        values["state"] = {"storageClassName": "shared"}
        [claim] = [
            d
            for d in self.render(values)
            if d["kind"] == "PersistentVolumeClaim" and d["metadata"]["name"] == "narwhal-state"
        ]
        self.assertEqual(claim["spec"]["storageClassName"], "shared")

    def test_monitoring_runs_with_the_releases_images(self):
        defaults = yaml.safe_load((CHART / "values.yaml").read_text())["monitoring"]
        self.assertIs(defaults["enabled"], True)
        images = {
            name: self.find("Deployment", name)["spec"]["template"]["spec"]["containers"][0][
                "image"
            ]
            for name in ("prometheus", "grafana")
        }
        self.assertEqual(
            images,
            {name: release_manifest.UPSTREAM[name] for name in ("prometheus", "grafana")},
        )

    def test_grafana_serves_the_dashboard_the_chart_holds(self):
        self.assertEqual(
            self.find("ConfigMap", "grafana-dashboards")["data"],
            {"narwhal.json": chart_dashboard()},
        )

    def test_a_chart_without_its_rendered_dashboard_is_refused(self):
        assert HELM is not None
        source = (OBSERVABILITY / "grafana-narwhal.json").read_text()
        for message, text in (("unrendered", source), ("missing", None), ("not JSON", "{")):
            with self.subTest(message), tempfile.TemporaryDirectory() as folder:
                chart = Path(folder) / "narwhal"
                shutil.copytree(CHART, chart)
                dashboard = chart / "files" / "observability" / "grafana-narwhal.json"
                if text is None:
                    dashboard.unlink()
                else:
                    dashboard.write_text(text)
                result = subprocess.run(
                    [HELM, "template", "fleet", str(chart), "-f", "-"],
                    input=json.dumps(self.values),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("run tools/maintenance/crd_schema.py", result.stderr)

    def test_the_controller_generates_grafanas_admin_login(self):
        env = {
            item["name"]: item["valueFrom"]["secretKeyRef"]
            for item in self.find("Deployment", "grafana")["spec"]["template"]["spec"][
                "containers"
            ][0]["env"]
            if "valueFrom" in item
        }
        self.assertEqual(
            env,
            {
                "GF_SECURITY_ADMIN_USER": {"name": "grafana-admin", "key": "user"},
                "GF_SECURITY_ADMIN_PASSWORD": {"name": "grafana-admin", "key": "password"},
            },
        )
        admin = {
            "secretName": "grafana-admin",
            "userKey": "user",
            "passwordKey": "password",
            "owner": "grafana",
        }
        self.assertEqual(self.settings()["grafanaAdmin"], admin)
        self.assertEqual(Settings.of(self.settings()).grafana_admin, admin)
        # The controller's own Role holds no Secret verb. The Secret admission policy lets its
        # create make Grafana's login when the Secret is Opaque, immutable and owned by the
        # Deployment grafana.
        self.assertEqual(self.secret_rules(), set())
        names, owner = self.secret_policy()
        self.assertIn('"grafana-admin"', names)
        self.assertIn("r.kind == 'Deployment'", owner)
        self.assertIn("r.name == 'grafana'", owner)

    def secret_policy(self, documents: list[dict] | None = None) -> tuple[str, str]:
        """Return the Secret admission policy's name rule and owner rule."""
        [policy] = [
            d
            for d in documents or self.documents
            if d["kind"] == "ValidatingAdmissionPolicy"
            and d["metadata"]["name"].endswith("-narwhal-secrets")
        ]
        expressions = [v["expression"] for v in policy["spec"]["validations"]]
        names = next(e for e in expressions if e.startswith("object.metadata.name in"))
        owner = next(e for e in expressions if "ownerReferences" in e)
        return names, owner

    def test_a_given_login_or_the_clusters_grafana_takes_no_secret_verb(self):
        given = copy.deepcopy(self.values)
        given["monitoring"] = {
            "grafana": {"admin": {"secretName": "site", "userKey": "u", "passwordKey": "p"}}
        }
        cluster = copy.deepcopy(self.values)
        cluster["monitoring"] = {
            "serviceMonitors": {"enabled": True},
            "dashboardConfigMap": {"enabled": True},
        }
        disabled = {**copy.deepcopy(self.values), "monitoring": {"enabled": False}}
        for name, values in (("given", given), ("cluster", cluster), ("disabled", disabled)):
            with self.subTest(name):
                documents = self.render(values)
                self.assertNotIn("grafanaAdmin", self.settings(documents))
                self.assertEqual(self.secret_rules(documents), set())
                self.assertNotIn("grafana-admin", self.secret_policy(documents)[0])
        [grafana] = [
            d
            for d in self.render(given)
            if d["kind"] == "Deployment" and d["metadata"]["name"] == "grafana"
        ]
        refs = [
            item["valueFrom"]["secretKeyRef"]
            for item in grafana["spec"]["template"]["spec"]["containers"][0]["env"]
            if "valueFrom" in item
        ]
        self.assertEqual(refs, [{"name": "site", "key": "u"}, {"name": "site", "key": "p"}])

    def test_the_release_renders_no_fleet_and_no_crd(self):
        kinds = {d["kind"] for d in self.documents}
        self.assertFalse(kinds & {fleet_resource.KIND, "CustomResourceDefinition"})


# The kinds the chart renders for the cluster's Prometheus Operator.
OPERATOR_KINDS = ("ServiceMonitor", "PodMonitor", "ScrapeConfig", "PrometheusRule")
# The target labels Prometheus Operator sets before a monitor's own relabelings, as `pod`,
# `service`, `container` and `endpoint` of a ServiceMonitor's target.
OPERATOR_LABELS = ("namespace", "service", "pod", "container", "endpoint")


def relabel(labels: dict[str, str], relabelings: list[dict]) -> dict[str, str] | None:
    """Return a target's labels after Prometheus applies `relabelings`, or None if dropped.

    `relabelings` is in the Prometheus Operator form. It covers the actions the chart's monitors
    use.
    """
    labels = dict(labels)
    for step in relabelings:
        action = step.get("action", "replace").lower()
        regex = re.compile(f"(?:{step.get('regex', '(.*)')})")
        if action == "labeldrop":
            labels = {k: v for k, v in labels.items() if not regex.fullmatch(k)}
            continue
        value = step.get("separator", ";").join(
            labels.get(name, "") for name in step.get("sourceLabels", [])
        )
        match = regex.fullmatch(value)
        if action == "keep":
            if not match:
                return None
        elif action == "replace":
            if match:
                template = re.sub(r"\$\{?(\d+)\}?", r"\\g<\1>", step.get("replacement", "$1"))
                labels[step["targetLabel"]] = match.expand(template)
        else:
            raise AssertionError(f"relabel has no {action}")
    labels.setdefault("instance", labels["__address__"])
    return {k: v for k, v in labels.items() if not k.startswith("__")}


@unittest.skipUnless(HELM, "helm is not installed")
class ClusterMonitoringTests(Rendering, unittest.TestCase):
    """A release that leaves Prometheus and Grafana to the cluster.

    It renders monitors, alert rules and a dashboard ConfigMap from the files the bundled stack
    reads, selecting what the controller builds by its labels and ports.
    """

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.root = Path(cls.folder.name)
        cls.values = chart_fixtures.cluster_monitoring()
        cls.documents = cls.render(cls.values)
        cls.bundled = cls.render(chart_fixtures.values())
        cls.config = yaml.safe_load((OBSERVABILITY / "prometheus.yml").read_text())
        cls.jobs = {job["job_name"]: job for job in cls.config["scrape_configs"]}

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def of(self, kind: str, documents: list[dict] | None = None) -> dict:
        [found] = [d for d in documents or self.documents if d["kind"] == kind]
        return found

    def kinds(self, documents: list[dict]) -> set[tuple[str, str]]:
        return {(d["kind"], d["metadata"]["name"]) for d in documents}

    def test_the_bundled_stack_is_the_default(self):
        defaults = yaml.safe_load((CHART / "values.yaml").read_text())["monitoring"]
        self.assertEqual(defaults["serviceMonitors"], {"enabled": False, "labels": {}})
        self.assertEqual(
            defaults["dashboardConfigMap"],
            {"enabled": False, "label": "grafana_dashboard", "labelValue": "1"},
        )
        kinds = self.kinds(self.bundled)
        for name in ("prometheus", "grafana"):
            self.assertIn(("Deployment", name), kinds)
        self.assertFalse({kind for kind, _ in kinds} & set(OPERATOR_KINDS))
        self.assertNotIn(("ConfigMap", "fleet-dashboard"), kinds)

    def test_the_cluster_runs_prometheus_and_grafana_instead(self):
        kinds = self.kinds(self.documents)
        self.assertLessEqual(
            {
                ("ServiceMonitor", "fleet-routers"),
                ("PodMonitor", "fleet-sidecars"),
                ("ScrapeConfig", "fleet-engines"),
                ("PrometheusRule", "fleet-alerts"),
                ("ConfigMap", "fleet-dashboard"),
            },
            kinds,
        )
        bundled = {(kind, name) for kind, name in self.kinds(self.bundled)}
        chart_stack = {
            (kind, name)
            for kind, name in bundled
            if name.startswith(("prometheus", "grafana")) and kind != "NetworkPolicy"
        }
        self.assertEqual(len(chart_stack), 8)
        self.assertFalse(chart_stack & kinds)
        # The chart runs no Prometheus, so the routers admit no pod by the Prometheus label.
        # networkPolicy.monitoring admits the cluster's.
        policy = self.of("NetworkPolicy")
        components = [
            peer["podSelector"]["matchLabels"]["app.kubernetes.io/component"]
            for peer in policy["spec"]["ingress"][0]["from"]
        ]
        self.assertEqual(components, ["haproxy", "gate", "router"])

    def test_the_alert_rules_are_the_bundled_rules(self):
        rules = self.of("PrometheusRule")
        alerts = yaml.safe_load((OBSERVABILITY / "prometheus-alerts.yml").read_text())
        self.assertEqual(rules["spec"], alerts)
        [bundled] = [
            d
            for d in self.bundled
            if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "prometheus"
        ]
        self.assertEqual(rules["spec"], yaml.safe_load(bundled["data"]["prometheus-alerts.yml"]))

    def test_the_dashboard_is_the_bundled_dashboard_labelled_for_the_grafana_sidecar(self):
        [dashboard] = [
            d
            for d in self.documents
            if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "fleet-dashboard"
        ]
        [bundled] = [
            d
            for d in self.bundled
            if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "grafana-dashboards"
        ]
        self.assertEqual(dashboard["data"], bundled["data"])
        self.assertEqual(dashboard["data"], {"narwhal.json": chart_dashboard()})
        self.assertEqual(dashboard["metadata"]["labels"]["grafana_dashboard"], "1")
        values = copy.deepcopy(self.values)
        values["monitoring"]["dashboardConfigMap"].update(label="dashboards", labelValue="narwhal")
        [labelled] = [
            d
            for d in self.render(values)
            if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "fleet-dashboard"
        ]
        self.assertEqual(labelled["metadata"]["labels"]["dashboards"], "narwhal")
        self.assertNotIn("grafana_dashboard", labelled["metadata"]["labels"])

    def test_the_monitors_select_what_the_controller_builds(self):
        from tests.deployment.test_kubernetes_objects import everything

        built = everything()
        [routers] = [
            d
            for d in built
            if d["kind"] == "Service" and d["metadata"]["name"] == objects.ROUTER_SERVICE
        ]
        monitor = self.of("ServiceMonitor")["spec"]
        self.assertLessEqual(
            monitor["selector"]["matchLabels"].items(), routers["metadata"]["labels"].items()
        )
        [endpoint] = monitor["endpoints"]
        self.assertIn(endpoint["port"], [port["name"] for port in routers["spec"]["ports"]])
        [engines] = [
            d
            for d in built
            if d["kind"] == "StatefulSet" and d["metadata"]["name"] == engine_set.STATEFULSET
        ]
        pods = self.of("PodMonitor")["spec"]
        template = engines["spec"]["template"]
        self.assertLessEqual(
            pods["selector"]["matchLabels"].items(), template["metadata"]["labels"].items()
        )
        [container, _] = [
            step
            for step in pods["podMetricsEndpoints"][0]["relabelings"]
            if step.get("action") == "keep"
        ]
        self.assertIn(container["regex"], [c["name"] for c in template["spec"]["containers"]])
        self.assertEqual(container["regex"], SIDECAR)
        # No other monitored Service or pod carries the labels a monitor selects.
        for selector, kinds, expected in (
            (monitor["selector"]["matchLabels"], ("Service",), [objects.ROUTER_SERVICE]),
            (
                pods["selector"]["matchLabels"],
                ("StatefulSet", "Deployment", "Job"),
                [engine_set.STATEFULSET],
            ),
        ):
            matched = [
                d["metadata"]["name"]
                for d in built
                if d["kind"] in kinds
                and selector.items()
                <= (
                    d["metadata"]["labels"]
                    if d["kind"] == "Service"
                    else d["spec"]["template"]["metadata"]["labels"]
                ).items()
            ]
            self.assertEqual(matched, expected)
        [haproxy] = [
            d for d in built if d["kind"] == "Service" and d["metadata"]["name"] == objects.HAPROXY
        ]
        [port] = haproxy["spec"]["ports"]
        [discovery] = self.of("ScrapeConfig")["spec"]["httpSDConfigs"]
        self.assertEqual(
            discovery["url"],
            f"http://{objects.HAPROXY}.{SERVICES}:{port['port']}/narwhal/targets",
        )
        self.assertIn(("GET", "/narwhal/targets"), objects.SERVING_ROUTES)

    def test_each_target_gets_the_bundled_job_address_and_fleet(self):
        """Relabelled as Prometheus does, each target gets the bundled job, address and fleet label.

        It also carries the namespace Prometheus Operator adds.
        """
        router_endpoint = self.of("ServiceMonitor")["spec"]["endpoints"][0]
        for n, address in enumerate(ROUTERS):
            discovered = {
                "__address__": f"10.0.0.{n}:8000",
                "__meta_kubernetes_pod_name": f"router-{n}",
                "job": "serviceMonitor/example/fleet-routers/0",
                **dict.fromkeys(OPERATOR_LABELS, f"router-{n}"),
                "namespace": chart_fixtures.NAMESPACE,
            }
            self.assertEqual(
                relabel(discovered, router_endpoint["relabelings"]),
                {
                    "job": "narwhal-router",
                    "instance": address,
                    "fleet": "fleet",
                    "namespace": chart_fixtures.NAMESPACE,
                },
            )
        # Each sidecar is a target at the port the controller annotated its pod with, at the address
        # its engine's attestation URL names. The other containers, and a pod not yet pinned, give
        # no target.
        sidecar_endpoint = self.of("PodMonitor")["spec"]["podMetricsEndpoints"][0]
        annotation = "__meta_kubernetes_pod_annotation_" + re.sub(
            "[^a-zA-Z0-9_]", "_", fleet_resource.ATTESTATION_PORT
        )
        found = []
        for n, port in ((1, "9001"), (2, "9102"), (3, "")):
            for container in ("checkpoint", "engine", SIDECAR):
                discovered = {
                    "__address__": "10.0.1.1",
                    "__meta_kubernetes_pod_name": f"engine-{n}",
                    "__meta_kubernetes_pod_container_name": container,
                    "job": "podMonitor/example/fleet-sidecars/0",
                    **dict.fromkeys(OPERATOR_LABELS, container),
                    "namespace": chart_fixtures.NAMESPACE,
                    **({annotation: port} if port else {}),
                }
                if target := relabel(discovered, sidecar_endpoint["relabelings"]):
                    found.append(target)
        self.assertEqual(
            found,
            [
                {
                    "job": "sidecars",
                    "instance": f"engine-{n}.engines.{chart_fixtures.NAMESPACE}.svc:{port}",
                    "fleet": "fleet",
                    "namespace": chart_fixtures.NAMESPACE,
                }
                for n, port in ((1, "9001"), (2, "9102"))
            ],
        )
        scrape = self.of("ScrapeConfig")["spec"]
        self.assertEqual(
            relabel({"__address__": "engine-1.engines:8100", "iid": "e1"}, scrape["relabelings"]),
            {"job": "engines", "instance": "engine-1.engines:8100", "iid": "e1", "fleet": "fleet"},
        )
        # The jobs are those of prometheus.yml, which the alert rules match.
        alerts = (OBSERVABILITY / "prometheus-alerts.yml").read_text()
        self.assertLessEqual(set(re.findall(r'job="([^"]+)"', alerts)), set(self.jobs))
        self.assertLessEqual({"narwhal-router", "sidecars", "engines"}, set(self.jobs))

    def test_the_monitors_scrape_as_the_bundled_prometheus_does(self):
        # The router rules count only samples of the last 30 seconds, so the cluster's
        # Prometheus scrapes at the bundled interval rather than its own default.
        interval = self.config["global"]["scrape_interval"]
        self.assertEqual(self.of("ServiceMonitor")["spec"]["endpoints"][0]["interval"], interval)
        self.assertEqual(
            self.of("PodMonitor")["spec"]["podMetricsEndpoints"][0]["interval"], interval
        )
        scrape = self.of("ScrapeConfig")["spec"]
        self.assertEqual(scrape["scrapeInterval"], interval)
        [source] = self.jobs["engines"]["http_sd_configs"]
        [discovery] = scrape["httpSDConfigs"]
        self.assertEqual(discovery["refreshInterval"], source["refresh_interval"])
        self.assertEqual(discovery["url"], source["url"].replace("<<targets>>", LOAD_BALANCER))

    def test_each_fleet_keeps_its_own_label_in_a_shared_prometheus(self):
        values = copy.deepcopy(self.values)
        values["monitoring"]["fleet"] = "fleet-b"
        other = self.render(values, namespace="other")
        for kind, endpoints in (
            ("ServiceMonitor", "endpoints"),
            ("PodMonitor", "podMetricsEndpoints"),
        ):
            for documents, namespace, fleet in (
                (self.documents, chart_fixtures.NAMESPACE, "fleet"),
                (other, "other", "fleet-b"),
            ):
                spec = self.of(kind, documents)["spec"]
                # Without a namespace selector, a monitor selects only its own namespace.
                self.assertNotIn("namespaceSelector", spec)
                [endpoint] = spec[endpoints]
                [step] = [s for s in endpoint["relabelings"] if s.get("targetLabel") == "fleet"]
                self.assertEqual(step["replacement"], fleet)
                self.assertIn(f".{namespace}.svc", json.dumps(endpoint["relabelings"]))
        [step] = [
            s
            for s in self.of("ScrapeConfig", other)["spec"]["relabelings"]
            if s.get("targetLabel") == "fleet"
        ]
        self.assertEqual(step["replacement"], "fleet-b")
        self.assertIn(
            "haproxy.other.svc", self.of("ScrapeConfig", other)["spec"]["httpSDConfigs"][0]["url"]
        )

    def test_the_cluster_prometheus_selects_the_objects_by_their_labels(self):
        for kind in OPERATOR_KINDS:
            labels = self.of(kind)["metadata"]["labels"]
            self.assertEqual(labels["release"], "kube-prometheus-stack", kind)
            self.assertEqual(labels["app.kubernetes.io/managed-by"], "Helm", kind)
        # A label of the value never replaces one of the chart's own.
        values = copy.deepcopy(self.values)
        values["monitoring"]["serviceMonitors"]["labels"]["app.kubernetes.io/name"] = "other"
        rule = self.of("PrometheusRule", self.render(values))
        self.assertEqual(rule["metadata"]["labels"]["app.kubernetes.io/name"], "narwhal")

    def test_the_alertmanager_url_is_refused_where_the_cluster_sends_the_alerts(self):
        # The cluster's Prometheus reads the PrometheusRule and sends its alerts to the
        # Alertmanager its own configuration names, so the value would do nothing.
        values = copy.deepcopy(self.values)
        values["monitoring"]["alertmanagerUrl"] = "http://alertmanager.monitoring:9093"
        result = self.helm(values)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unset monitoring.alertmanagerUrl", result.stderr)
        # The chart's own Prometheus takes it.
        values = chart_fixtures.values()
        values["monitoring"]["alertmanagerUrl"] = "http://alertmanager.monitoring:9093"
        self.assertEqual(self.helm(values).returncode, 0)

    def test_cluster_monitoring_values(self):
        # The chart's Grafana reads only the chart's Prometheus.
        values = chart_fixtures.values()
        values["monitoring"]["serviceMonitors"] = {"enabled": True}
        result = self.helm(values)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("set monitoring.dashboardConfigMap.enabled as well", result.stderr)
        # The cluster's Grafana with the chart's Prometheus, which needs its image.
        values = chart_fixtures.values()
        values["monitoring"]["dashboardConfigMap"] = {"enabled": True}
        del values["monitoring"]["grafana"]["image"], values["monitoring"]["grafana"]["admin"]
        kinds = self.kinds(self.render(values))
        self.assertIn(("Deployment", "prometheus"), kinds)
        self.assertIn(("ConfigMap", "fleet-dashboard"), kinds)
        self.assertNotIn(("Deployment", "grafana"), kinds)
        self.assertFalse({kind for kind, _ in kinds} & set(OPERATOR_KINDS))
        values["monitoring"]["prometheus"]["image"] = ""
        self.assertNotEqual(self.helm(values).returncode, 0)
        # Labels are Kubernetes labels.
        cases = {
            "'bad key!'": lambda v: v["monitoring"]["serviceMonitors"]["labels"].update(
                {"bad key!": "x"}
            ),
            "'bad value!'": lambda v: v["monitoring"]["serviceMonitors"]["labels"].update(
                {"team": "bad value!"}
            ),
            "'bad label!'": lambda v: v["monitoring"]["dashboardConfigMap"].update(
                label="bad label!"
            ),
            "'not a value!'": lambda v: v["monitoring"]["dashboardConfigMap"].update(
                labelValue="not a value!"
            ),
        }
        for message, change in cases.items():
            with self.subTest(message):
                values = copy.deepcopy(self.values)
                change(values)
                result = self.helm(values)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)


# The long-running pods that keep a ReadWriteMany claim, with the reason. The controller holds every
# run directory on the state claim. Direct engines hand KV over through slot files on their shared
# claim. docs/deploy/Kubernetes.md#storage-on-a-lost-node says to mount both soft.
KEPT_RWX = {
    ("Deployment", f"{CONTROLLER}"): "narwhal-state",
    ("StatefulSet", "engine"): "narwhal-engine-shared",
}
LONG_RUNNING = ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Pod")
PICKER = "fleet-endpoint-picker"


@unittest.skipUnless(HELM, "helm is not installed")
class LongRunningPodTests(Rendering, unittest.TestCase):
    """A long-running pod mounts no ReadWriteMany claim unless it must.

    A node cut off from an NFS server mounted `hard` cannot shut down while any pod's last unmount
    of the share waits for the server.
    """

    def held(self, documents: list[dict]) -> dict[tuple[str, str], set[str]]:
        """Each long-running workload, and the ReadWriteMany or state claims it mounts."""
        shared = {
            d["metadata"]["name"]
            for d in documents
            if d["kind"] == "PersistentVolumeClaim"
            and "ReadWriteMany" in d["spec"].get("accessModes", [])
        }
        found = {}
        for document in documents:
            if document["kind"] not in LONG_RUNNING:
                continue
            spec = document["spec"]
            pod = spec["template"]["spec"] if "template" in spec else spec
            claims = {
                volume["persistentVolumeClaim"]["claimName"]
                for volume in pod.get("volumes") or []
                if "persistentVolumeClaim" in volume
            }
            found[(document["kind"], document["metadata"]["name"])] = claims & (
                shared | {"narwhal-state"}
            )
        return found

    def test_no_long_running_pod_of_the_chart_mounts_a_shared_claim_it_need_not(self):
        storage = {"storageClassName": "local", "size": "1Gi"}
        monitored = chart_fixtures.values()
        monitored["monitoring"]["prometheus"]["storage"] = storage
        monitored["monitoring"]["grafana"]["storage"] = storage
        for name, values in (
            ("fleet", chart_fixtures.values()),
            ("monitoring storage", monitored),
            ("direct engines", chart_fixtures.direct_example()),
            ("cluster monitoring", chart_fixtures.cluster_monitoring()),
            ("gateway route", chart_fixtures.gateway("httpRoute")),
            ("inference pool", chart_fixtures.gateway("inferencePool")),
            (
                "inference pool, cluster monitoring",
                chart_fixtures.gateway("inferencePool", chart_fixtures.cluster_monitoring()),
            ),
        ):
            documents = self.render(values)
            with self.subTest(name):
                found = self.held(documents)
                held = {key: claims for key, claims in found.items() if claims}
                self.assertEqual(
                    held, {key: {KEPT_RWX[key]} for key in held if key in KEPT_RWX}, held
                )
                self.assertIn(("Deployment", CONTROLLER), held)
                if values.get("gateway", {}).get("mode") == "inferencePool":
                    # The endpoint picker runs for as long as the pool does.
                    self.assertEqual(found[("Deployment", PICKER)], set())
                # Prometheus and Grafana keep their data on ReadWriteOnce claims.
                for document in documents:
                    if document["kind"] == "PersistentVolumeClaim" and document["metadata"][
                        "name"
                    ] in ("prometheus", "grafana"):
                        self.assertEqual(document["spec"]["accessModes"], ["ReadWriteOnce"])

    def test_the_engines_the_controller_builds_mount_no_claim_but_the_models(self):
        # The engine pods keep their records and the sidecar's evidence in an emptyDir, which
        # the sidecar serves to the gate Jobs, and take its launch files from a ConfigMap.
        from tests.deployment.test_kubernetes_objects import INPUTS, fleet

        documents = objects.engines(fleet(), INPUTS["engines"])
        self.assertEqual({key: c for key, c in self.held(documents).items() if c}, {})
        [statefulset] = [d for d in documents if d["kind"] == "StatefulSet"]
        volumes = statefulset["spec"]["template"]["spec"]["volumes"]
        self.assertEqual(
            [v["name"] for v in volumes if "persistentVolumeClaim" in v],
            [v["name"] for v in volumes if v["name"] == "model" and "persistentVolumeClaim" in v],
        )
        self.assertNotIn("narwhal-state", json.dumps(volumes))

    def test_the_routers_and_haproxy_the_controller_builds_mount_no_claim(self):
        from tests.deployment.test_kubernetes_objects import router_fleet, router_settings

        fleet = router_fleet()
        for settings in (router_settings(storage_class="", size=""), router_settings()):
            documents = [*objects.routers(fleet, settings), *objects.haproxy(fleet)]
            with self.subTest(storage=settings.storage_class or "emptyDir"):
                self.assertEqual(
                    {key: claims for key, claims in self.held(documents).items() if claims}, {}
                )
                for document in documents:
                    if document["kind"] in LONG_RUNNING:
                        volumes = document["spec"]["template"]["spec"]["volumes"]
                        self.assertEqual(
                            [v for v in volumes if "persistentVolumeClaim" in v], [], document
                        )

    def test_the_held_claims_are_found(self):
        # The checks above fail when a long-running pod mounts the state claim.
        from tests.deployment.test_kubernetes_objects import router_fleet

        documents = self.render(chart_fixtures.values())
        haproxy = objects.haproxy(router_fleet())
        [deployment] = [d for d in haproxy if d["kind"] == "Deployment"]
        broken = copy.deepcopy(deployment)
        broken["spec"]["template"]["spec"]["volumes"].append(
            {"name": "state", "persistentVolumeClaim": {"claimName": "narwhal-state"}}
        )
        held = self.held([*documents, broken])
        self.assertEqual(held[("Deployment", "haproxy")], {"narwhal-state"})


class DirectEngineSetTests(unittest.TestCase):
    def test_the_command_is_the_backends_direct_start_in_the_pod(self):
        engines = chart_fixtures.direct_engines(
            resources={
                "requests": {"cpu": "3", "memory": "1Gi"},
                "limits": {"cpu": "3", "memory": "1Gi"},
            }
        )
        expected = (
            load_backend("llamacpp")
            .direct_start()
            .command(
                Path("/app/llama-server"),
                DirectEngine(
                    model=Path(direct_engine_set.MODEL_MOUNT) / "model.gguf",
                    served_name="example-model",
                    host="$(NARWHAL_POD_IP)",
                    port=direct_engine_set.PORT,
                    runtime=chart_fixtures.LLAMACPP_RUNTIME,
                    shared_dir=Path(direct_engine_set.SHARED_MOUNT),
                    accelerated=False,
                    threads=3,
                ),
            )
        )
        self.assertEqual(engines["command"], expected)
        # The library path is the image's own, never the caller's.
        with patch.dict(os.environ, {"LD_LIBRARY_PATH": "/workstation/lib"}):
            again = chart_fixtures.direct_engines()
        self.assertEqual(again["env"], [{"name": "LD_LIBRARY_PATH", "value": "/app"}])

    def test_values_the_kubelet_would_expand_are_escaped(self):
        engines = chart_fixtures.direct_engines(served_name="price-$(HOME)")
        self.assertIn("price-$$(HOME)", engines["command"])
        self.assertIn("$(NARWHAL_POD_IP)", engines["command"])

    def test_direct_values_refuse_what_cannot_serve(self):
        for overrides, message in (
            ({"count": 1}, "at least two engines"),
            ({"backend": "vllm"}, "no direct engine start"),
            (
                {"resources": {"requests": {"cpu": "500m"}, "limits": {"cpu": "500m"}}},
                "whole CPUs",
            ),
        ):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                chart_fixtures.direct_engines(**overrides)

    def test_the_fleet_names_each_pod_by_its_service(self):
        engines = chart_fixtures.direct_engines(count=4)
        fleet = direct_engine_set.fleet_engines(engines)
        domain = f"engines.{chart_fixtures.NAMESPACE}.svc.cluster.local"
        self.assertEqual(
            [engine["url"] for engine in fleet],
            [f"http://engine-{n}.{domain}:{direct_engine_set.PORT}" for n in range(1, 5)],
        )
        self.assertEqual([e["role"] for e in fleet], ["prefill", "prefill", "decode", "decode"])


@unittest.skipUnless(HELM, "helm is not installed")
class DirectChartTests(Rendering, unittest.TestCase):
    """The chart with engines that start directly from their image."""

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.root = Path(cls.folder.name)
        cls.values = chart_fixtures.direct_example()
        cls.documents = cls.render(cls.values)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_each_engine_pod_runs_the_rendered_command_on_its_own_ip(self):
        engines = self.find("StatefulSet", "engine")
        self.assertEqual(engines["spec"]["replicas"], 2)
        self.assertEqual(engines["spec"]["ordinals"], {"start": 1})
        self.assertEqual(engines["spec"]["updateStrategy"], {"type": "OnDelete"})
        spec = engines["spec"]["template"]["spec"]
        [container] = spec["containers"]
        direct = self.values["directEngines"]
        self.assertEqual(container["command"], direct["command"])
        self.assertEqual(container["image"], direct["image"])
        self.assertEqual(container["resources"], direct["resources"])
        self.assertEqual(
            container["env"][0],
            {"name": "NARWHAL_POD_IP", "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}}},
        )
        self.assertNotIn("hostNetwork", spec)
        self.assertNotIn("shareProcessNamespace", spec)
        mounts = {m["name"]: m for m in container["volumeMounts"]}
        self.assertEqual(mounts["model"]["mountPath"], direct["modelMount"])
        self.assertTrue(mounts["model"]["readOnly"])
        self.assertEqual(mounts["shared"]["mountPath"], direct["sharedMount"])
        volumes = {v["name"]: v for v in spec["volumes"]}
        self.assertEqual(
            volumes["shared"]["persistentVolumeClaim"]["claimName"], "narwhal-engine-shared"
        )
        claim = self.find("PersistentVolumeClaim", "narwhal-engine-shared")
        self.assertEqual(claim["spec"]["accessModes"], ["ReadWriteMany"])
        service = self.find("Service", "engines")
        self.assertEqual(service["spec"]["ports"][0]["port"], direct["port"])
        self.assertEqual(
            service["spec"]["selector"], engines["spec"]["template"]["metadata"]["labels"]
        )

    def test_nothing_writes_the_state_volume_and_no_engine_attests(self):
        kinds = {d["kind"] for d in self.documents}
        self.assertNotIn("Job", kinds)
        self.assertNotIn(fleet_resource.KIND, kinds)
        for document in self.documents:
            if document["kind"] not in ("StatefulSet", "Deployment"):
                continue
            if document["metadata"]["name"] == CONTROLLER:
                continue
            spec = document["spec"]["template"]["spec"]
            for volume in spec.get("volumes", []):
                source = volume.get("persistentVolumeClaim", {})
                if source.get("claimName") == self.values["directEngines"]["stateClaim"]:
                    self.assertTrue(source.get("readOnly"), document["metadata"]["name"])
        engine = self.find("StatefulSet", "engine")["spec"]["template"]["spec"]
        claims = {v.get("persistentVolumeClaim", {}).get("claimName") for v in engine["volumes"]}
        self.assertNotIn(self.values["directEngines"]["stateClaim"], claims)

    def test_direct_engines_need_no_exemption_from_the_admission_policy(self):
        # Helm applies them as the installing user, so the policy trusts nothing about them.
        engine = self.find("StatefulSet", "engine")
        labels = engine["spec"]["template"]["metadata"]["labels"]
        self.assertEqual(labels["app.kubernetes.io/component"], "direct-engine")
        spec = engine["spec"]["template"]["spec"]
        self.assertNotIn("hostNetwork", spec)
        self.assertEqual(spec["securityContext"], {"seccompProfile": {"type": "RuntimeDefault"}})
        for container in spec["containers"]:
            self.assertNotIn("capabilities", container.get("securityContext", {}))

    def test_direct_values_are_refused_where_they_cannot_make_one_fleet(self):
        incomplete = copy.deepcopy(self.values)
        del incomplete["directEngines"]["command"]
        tagged = copy.deepcopy(self.values)
        tagged["directEngines"]["image"] = "llama.cpp:server"
        single = copy.deepcopy(self.values)
        single["directEngines"]["count"] = 1
        crossed = copy.deepcopy(self.values)
        crossed["directEngines"]["sharedMount"] = crossed["directEngines"]["modelMount"]
        cases = {
            "missing property 'command'": incomplete,
            "/directEngines/image": tagged,
            "/directEngines/count": single,
            "give each its own": crossed,
        }
        for message, values in cases.items():
            with self.subTest(message):
                result = self.helm(values)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
        result = self.helm(self.values, namespace="other")
        self.assertIn("install the release there", result.stderr)


if __name__ == "__main__":
    unittest.main()
