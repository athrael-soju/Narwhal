"""The engine sets the narwhal chart renders, controller-built and direct."""

import copy
import json
import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from narwhal.backends import load as load_backend
from narwhal.deployment.launch_engine import engine_set
from narwhal.deployment.provision import direct_engine_set
from narwhal.deployment.provision.direct_start import DirectEngine
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from tests.deployment import chart_fixtures
from tests.deployment.chart_rendering import (
    CHART,
    CONTROLLER,
    ROOT,
    Comparison,
    Rendering,
    containers,
    started,
)
from tests.tools import needs_helm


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


@needs_helm
class DirectChartTests(Rendering, unittest.TestCase):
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
