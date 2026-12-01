"""Tests for the reference layouts under `deploy/layouts`.

The SSH layout is the fleet `narwhal deploy init` writes for two faked hosts. Each Kubernetes
layout holds only what the controller cannot default, and passes `plan` with its machines' values.
A Kubernetes layout's chart values are the ones its page shows.
"""

from __future__ import annotations

import re
import unittest
from secrets import token_hex
from typing import Any

import yaml

from narwhal.deployment import fleet_spec
from tests.deployment import deploy_hosts, layouts, test_deploy
from tests.deployment.test_kubernetes_cli import WorkstationTest

ROOT = layouts.ROOT
REPOSITORY = "https://github.com/athrael-soju/Narwhal/{}/main/deploy/layouts/"


def leaves(item: Any, path: str = "") -> dict[str, Any]:
    """Each scalar of `item` by its dotted path."""
    if isinstance(item, dict):
        found: dict[str, Any] = {}
        for key, value in item.items():
            found.update(leaves(value, f"{path}.{key}" if path else str(key)))
        return found
    if isinstance(item, list) and any(isinstance(v, (dict, list)) for v in item):
        found = {}
        for index, value in enumerate(item):
            found.update(leaves(value, f"{path}[{index}]"))
        return found
    return {path: item}


class LayoutFileTests(unittest.TestCase):
    """The shipped files against what init writes."""

    def test_each_layout_is_what_init_writes_now(self):
        for layout in layouts.LAYOUTS:
            for name, text in layouts.texts(layout).items():
                with self.subTest(layout=layout.name, file=name):
                    shipped = (layouts.DIRECTORY / layout.name / name).read_text()
                    self.assertEqual(
                        shipped,
                        text,
                        "run .venv/bin/python -m tests.deployment.layouts to write the layouts",
                    )

    def test_the_layouts_directory_holds_only_the_layouts(self):
        shipped = {
            path.relative_to(layouts.DIRECTORY).as_posix()
            for path in layouts.DIRECTORY.rglob("*")
            if path.is_file()
        }
        expected = {f"{layout.name}/{layouts.FLEET}" for layout in layouts.LAYOUTS}
        self.assertEqual(shipped, expected)

    def test_no_layout_holds_a_placeholder(self):
        for layout in layouts.LAYOUTS:
            text = (layouts.DIRECTORY / layout.name / layouts.FLEET).read_text()
            with self.subTest(layout=layout.name):
                self.assertNotIn("CHANGE-ME", text)
                self.assertNotIn("Set:", text if not layout.kubernetes else "")

    def test_the_ssh_layout_runs_one_router_and_names_no_slo_target(self):
        spec = layouts.document(layouts.BY_NAME["ssh"])["spec"]
        self.assertEqual(sorted(spec["slo"]), ["routerOverheadS"])
        for role in ("standby", "loadBalancer", "lease"):
            self.assertNotIn(role, spec["ssh"])
        self.assertEqual(spec["engines"]["image"], layouts.ENGINE)
        self.assertEqual(spec["engines"]["model"]["treeSha256"], layouts.TREE)

    def test_a_kubernetes_layout_holds_only_what_the_controller_cannot_default(self):
        for layout in layouts.KUBERNETES:
            with self.subTest(layout=layout.name):
                document = layouts.document(layout)
                spec = document["spec"]
                # The controller defaults the image and generates the Secrets, the first
                # discover pins the tree, and fleet-limits derives the SLO targets.
                self.assertEqual(sorted(spec), ["engines"])
                self.assertNotIn("image", spec["engines"])
                self.assertNotIn("apiKeySecret", spec["engines"])
                self.assertNotIn("treeSha256", spec["engines"]["model"])
                self.assertNotIn("nodeCount", spec["engines"])
                examples = {".".join(map(str, example.path)) for example in layout.examples} - {
                    "metadata.namespace"
                }
                self.assertEqual({f"spec.{path}" for path in examples}, set(leaves(spec, "spec")))

    def test_discover_places_the_engines_as_each_layout_says(self):
        for layout in layouts.LAYOUTS:
            with self.subTest(layout=layout.name):
                self.assertEqual(layouts.engine_machines(layout), layout.engines)
                engines = layouts.document(layout)["spec"]["engines"]
                # init writes no topology.
                self.assertNotIn("nodes", engines)
                self.assertNotIn("ports", engines)
        # Engines alternate between the nodes, so each node keeps two through the other's loss.
        self.assertEqual(layouts.BY_NAME["kubernetes"].engines, (0, 1, 0, 1))
        # The layout names no device plugin resource, so it fits any cluster: access takes
        # the GPU resource the nodes offer, and the engines send KV over ucx_tcp until the
        # fleet names an RDMA resource.
        engines = layouts.document(layouts.BY_NAME["kubernetes"])["spec"]["engines"]
        self.assertNotIn("resources", engines)


class GettingStartedTests(unittest.TestCase):
    """The pages keep init as the way in and link their layout."""

    def page(self, layout: layouts.Layout) -> str:
        return (ROOT / "docs/deploy/getting-started" / f"{layout.page}.md").read_text()

    def test_each_page_links_its_layout_where_it_writes_the_fleet(self):
        for layout in layouts.LAYOUTS:
            with self.subTest(layout=layout.name):
                text = self.page(layout)
                # GitHub shows a directory under tree/ and a file under blob/.
                kind = "tree" if layout.kubernetes else "blob"
                link = text.find(REPOSITORY.format(kind) + layout.name)
                if layout.kubernetes:
                    # A Kubernetes fleet needs no init.
                    self.assertGreater(link, text.index("## Writing the fleet"))
                    self.assertNotIn("deploy init", text)
                    continue
                self.assertGreater(link, text.index("## Writing the fleet with init"))
                self.assertLess(text.index("narwhal deploy init"), link)

    def test_no_page_asks_for_a_placeholder(self):
        for path in sorted((ROOT / "docs").rglob("*.md")):
            with self.subTest(page=path.relative_to(ROOT).as_posix()):
                text = path.read_text()
                self.assertNotIn("CHANGE-ME", text)
                self.assertNotIn("convert-env", text)

    def test_each_kubernetes_page_installs_the_chart_with_no_values_file(self):
        for layout in layouts.KUBERNETES:
            with self.subTest(layout=layout.name):
                self.assertEqual(
                    sorted(path.name for path in (layouts.DIRECTORY / layout.name).iterdir()),
                    [layouts.FLEET],
                )
                text = self.page(layout)
                [install] = re.findall(r"^helm install .*?(?<!\\)$", text, re.M | re.S)
                self.assertIn("oci://ghcr.io/athrael-soju/charts/narwhal ", install)
                self.assertNotIn("--values", install)
                self.assertNotIn("--set", install)


class KubernetesLayoutTests(WorkstationTest):
    """Each Kubernetes layout, with the stub cluster's values, against the stub cluster."""

    def setUp(self):
        super().setUp()
        self.work = self.root / "workstation"
        self.work.mkdir(exist_ok=True)

    def test_each_layout_with_its_cluster_values_passes_plan(self):
        for layout in layouts.KUBERNETES:
            with self.subTest(layout=layout.name):
                path = self.work / f"{layout.name}.yaml"
                filled = layouts.replace(layouts.document(layout), layouts.synthetic(layout))
                path.write_text(yaml.safe_dump(filled))
                code, result, err = self.deploy("plan", "--fleet", str(path))
                self.assertEqual(code, 0, (result, err))
                # The layout names no engines, which discover derives, so plan has none to
                # judge against a node loss.
                notes = [note for note in result["data"]["notes"] if "node loss" in note]
                self.assertEqual(notes, [])


class SshLayoutTests(unittest.TestCase):
    """The SSH layout, with the faked hosts' values, against the deployment tests' hosts."""

    deploy = test_deploy.DeployTests.deploy

    def setUp(self):
        test_deploy.DeployTests.setUp(self)

    def test_the_layout_with_its_hosts_values_passes_plan(self):
        layout = layouts.BY_NAME["ssh"]
        secrets = self.root / "narwhal-fleet-secrets.yaml"
        secrets.write_text(f"routerToken: {token_hex(32)}\nengineKey: {token_hex(32)}\n")
        secrets.chmod(0o600)
        values = {
            "spec.ssh.hosts[0].destination": "deploy@h1",
            "spec.ssh.hosts[1].destination": "deploy@h2",
            "spec.ssh.knownHosts": self.env["NARWHAL_SSH_KNOWN_HOSTS"],
            "spec.ssh.secretsFile": str(secrets),
            "spec.release.version": self.env["NARWHAL_RELEASE_VERSION"],
            "spec.release.manifestSha256": deploy_hosts.MANIFEST_SHA256,
            "spec.ssh.modelDir": self.env["NARWHAL_MODEL_DIR"],
            "spec.ssh.runDir": self.env["NARWHAL_RUN_DIR"],
        }
        path = self.root / "ssh.yaml"
        path.write_text(yaml.safe_dump(layouts.replace(layouts.document(layout), values)))
        code, result = self.deploy("plan", "--fleet", str(path))
        self.assertEqual(code, 0, (result, self.stderr.getvalue()))


class ChartEndToEndLayoutTests(unittest.TestCase):
    """chart-e2e applies each Kubernetes layout with the kind cluster's values.

    The unit suite builds the same documents, since chart-e2e runs outside it.
    """

    def test_each_kubernetes_layout_builds_a_fleet_the_schema_accepts(self):
        from tools.maintenance import chart_e2e

        image = "registry.example.com/engine@sha256:" + "a" * 64
        for layout in layouts.KUBERNETES:
            with self.subTest(layout=layout.name):
                document = chart_e2e.layout_document(layout, image, None)  # type: ignore[arg-type]
                self.assertEqual(document["metadata"]["namespace"], chart_e2e.NAMESPACE)
                self.assertEqual(document["spec"]["until"], "discover")
                self.assertEqual(
                    fleet_spec.check_document(document, target="kubernetes"), [], document
                )


if __name__ == "__main__":
    unittest.main()
