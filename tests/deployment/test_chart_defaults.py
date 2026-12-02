"""The narwhal chart's defaults and its long-running pods."""

import copy
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes.controller.settings import Settings
from narwhal.deployment.spec import release_manifest
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.observability.stack.chart_dashboard import chart_dashboard
from tests.deployment import chart_fixtures
from tests.deployment.chart_rendering import (
    CHART,
    CONTROLLER,
    OBSERVABILITY,
    Rendering,
    rules,
)
from tests.tools import HELM, needs_helm
from tools.maintenance import release_artifacts


@needs_helm
class DefaultsTests(Rendering, unittest.TestCase):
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


KEPT_RWX = {
    ("Deployment", f"{CONTROLLER}"): "narwhal-state",
    ("StatefulSet", "engine"): "narwhal-engine-shared",
}


LONG_RUNNING = ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Pod")


PICKER = "fleet-endpoint-picker"


@needs_helm
class LongRunningPodTests(Rendering, unittest.TestCase):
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
                    self.assertEqual(found[("Deployment", PICKER)], set())
                for document in documents:
                    if document["kind"] == "PersistentVolumeClaim" and document["metadata"][
                        "name"
                    ] in ("prometheus", "grafana"):
                        self.assertEqual(document["spec"]["accessModes"], ["ReadWriteOnce"])

    def test_the_engines_the_controller_builds_mount_no_claim_but_the_models(self):
        from tests.deployment.fleet_objects import INPUTS, fleet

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
        from tests.deployment.fleet_objects import router_fleet, router_settings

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
        from tests.deployment.fleet_objects import router_fleet

        documents = self.render(chart_fixtures.values())
        haproxy = objects.haproxy(router_fleet())
        [deployment] = [d for d in haproxy if d["kind"] == "Deployment"]
        broken = copy.deepcopy(deployment)
        broken["spec"]["template"]["spec"]["volumes"].append(
            {"name": "state", "persistentVolumeClaim": {"claimName": "narwhal-state"}}
        )
        held = self.held([*documents, broken])
        self.assertEqual(held[("Deployment", "haproxy")], {"narwhal-state"})
