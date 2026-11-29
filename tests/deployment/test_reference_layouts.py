"""The reference layouts under `deploy/layouts`: each is the fleet `narwhal deploy init` writes
for its getting-started layout, apart from the values that name the site, and each passes
`plan` once those are set. A Kubernetes layout's chart values are the ones its page shows."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import unittest
from typing import Any

import yaml

from narwhal.deployment import placeholders
from tests.deployment import chart_schema, layouts, test_deploy
from tests.deployment.test_deploy_init import InitRig
from tests.deployment.test_doc_fleet_examples import BLOCK, SET_FILE, merged
from tools.maintenance import crd_schema, release_artifacts

ROOT = layouts.ROOT
PLACEHOLDER = layouts.PLACEHOLDER
REPOSITORY = "https://github.com/athrael-soju/Narwhal/{}/main/deploy/layouts/"


def leaves(item: Any, path: str = "") -> dict[str, Any]:
    """Each scalar of `item` by its dotted path, with a launch entry named by its variable."""
    if isinstance(item, dict):
        found: dict[str, Any] = {}
        for key, value in item.items():
            found.update(leaves(value, f"{path}.{key}" if path else str(key)))
        return found
    if isinstance(item, list) and path.endswith("engines.launch"):
        return {f"{path}.{entry['name']}": entry["value"] for entry in item}
    if isinstance(item, list) and any(isinstance(v, (dict, list)) for v in item):
        found = {}
        for index, value in enumerate(item):
            found.update(leaves(value, f"{path}[{index}]"))
        return found
    return {path: item}


def dotted(path: tuple[Any, ...]) -> str:
    text = "spec"
    for key in path:
        text += f"[{key}]" if isinstance(key, int) else f".{key}"
    return text


class LayoutFileTests(unittest.TestCase):
    """The shipped files against what init writes now."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.written = {layout.name: layouts.initialize(layout) for layout in layouts.LAYOUTS}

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
        expected = {f"{layout.name}/{name}" for layout in layouts.LAYOUTS for name in layout.files}
        self.assertEqual(shipped, expected)

    def test_a_layout_differs_from_init_only_in_the_values_that_name_the_site(self):
        for layout in layouts.LAYOUTS:
            with self.subTest(layout=layout.name):
                init = leaves(yaml.safe_load(self.written[layout.name].text))
                shipped = leaves(layouts.document(layout))
                site = {dotted(s.path) for s in layout.site}
                differs = {
                    path
                    for path in init.keys() | shipped.keys()
                    if init.get(path) != shipped.get(path)
                }
                witness = set()
                if layout.witness:
                    index = len(layout.hosts)
                    witness = {
                        f"spec.ssh.hosts[{index}].name",
                        f"spec.ssh.hosts[{index}].destination",
                        "spec.ssh.lease.witnessHost",
                    }
                    self.assertEqual(shipped["spec.ssh.lease.witnessHost"], layouts.WITNESS)
                self.assertEqual(differs, site | witness)
                for path in site:
                    self.assertNotEqual(init[path], PLACEHOLDER, path)
                    self.assertEqual(shipped[path], PLACEHOLDER, path)

    def test_every_value_init_could_not_derive_stays_a_placeholder(self):
        for layout in layouts.LAYOUTS:
            with self.subTest(layout=layout.name):
                own = set(placeholders.paths(yaml.safe_load(self.written[layout.name].text)))
                shipped = set(placeholders.paths(layouts.document(layout)))
                self.assertLessEqual(own - {"spec.ssh.lease.witnessHost"}, shipped)

    def test_a_layout_names_no_machine_of_the_faked_discovery(self):
        for layout in layouts.LAYOUTS:
            for name in layout.files:
                text = (layouts.DIRECTORY / layout.name / name).read_text()
                with self.subTest(layout=layout.name, file=name):
                    self.assertEqual([fake for fake in layouts.FAKES if fake in text], [])

    def test_init_places_the_engines_as_each_layout_says(self):
        two_nodes = layouts.BY_NAME["kubernetes-two-nodes"]
        # Engines alternate between the nodes, so each node keeps two through the other's loss.
        self.assertEqual(two_nodes.engines, (0, 1, 0, 1))
        nodes = layouts.document(two_nodes)["spec"]["engines"]["nodes"]
        self.assertEqual(len(nodes), 4)
        self.assertEqual(
            [n.get("ports", {}).get("engine") for n in nodes], [None, None, 8002, 8002]
        )
        one_node = layouts.document(layouts.BY_NAME["kubernetes-one-node"])["spec"]["engines"]
        self.assertEqual(one_node["nodes"][1]["ports"]["engine"], 8002)
        self.assertNotIn("rdma", one_node["resources"])

    def test_the_two_host_layout_names_its_witness_and_survives_either_router_host(self):
        ssh = layouts.document(layouts.BY_NAME["ssh-two-hosts"])["spec"]["ssh"]
        self.assertEqual([host["name"] for host in ssh["hosts"]], ["node-1", "node-2", "witness"])
        self.assertEqual(ssh["lease"], {"kind": "witness", "witnessHost": "witness"})
        self.assertEqual(ssh["standby"]["host"], "node-2")
        one = layouts.document(layouts.BY_NAME["ssh-one-host"])["spec"]["ssh"]
        for role in ("standby", "loadBalancer", "lease"):
            self.assertNotIn(role, one)


class PlaceholderPathTests(unittest.TestCase):
    def test_a_named_entry_that_is_no_launch_entry_is_named_by_its_index(self):
        document = {
            "spec": {
                "engines": {"launch": [{"name": "NARWHAL_GPU_IDS", "value": PLACEHOLDER}]},
                "ssh": {"hosts": [{"name": "witness", "destination": PLACEHOLDER}]},
            }
        }
        self.assertEqual(
            list(placeholders.paths(document)),
            ["spec.engines.launch entry NARWHAL_GPU_IDS", "spec.ssh.hosts[0].destination"],
        )


class GettingStartedTests(unittest.TestCase):
    """The pages keep init as the way in and link their layout."""

    def page(self, layout: layouts.Layout) -> str:
        return (ROOT / "docs/deploy/getting-started" / f"{layout.page}.md").read_text()

    def test_each_page_links_its_layout_after_init(self):
        for layout in layouts.LAYOUTS:
            with self.subTest(layout=layout.name):
                text = self.page(layout)
                # GitHub shows a directory under tree/ and a file under blob/.
                kind = "tree" if layout.kubernetes else "blob"
                link = text.find(REPOSITORY.format(kind) + layout.name)
                self.assertGreater(link, text.index("## Writing the fleet with init"))
                self.assertLess(text.index("narwhal deploy init"), link)

    def test_the_chart_values_are_the_ones_the_page_writes(self):
        def generic(item: Any) -> Any:
            if isinstance(item, dict):
                return {k: generic(v) for k, v in item.items() if k != "runtimeClassNames"}
            if isinstance(item, str) and "<" in item:
                return PLACEHOLDER
            return item

        for layout in layouts.KUBERNETES:
            with self.subTest(layout=layout.name):
                text = self.page(layout)
                after = text[text.index("config/helm/controller.yaml") :]
                block = yaml.safe_load(BLOCK.search(after)["body"])
                self.assertEqual(generic(block), layouts.document(layout, layouts.VALUES))


class KubernetesLayoutTests(InitRig):
    """Each Kubernetes layout, its placeholders set, against the stub cluster."""

    def test_each_layout_with_its_site_values_set_passes_plan(self):
        for layout in layouts.KUBERNETES:
            with self.subTest(layout=layout.name):
                path = self.work / f"{layout.name}.yaml"
                filled = layouts.fill(layouts.document(layout), layouts.synthetic(layout))
                path.write_text(yaml.safe_dump(filled))
                code, result, err = self.plan_file(path)
                self.assertEqual(code, 0, (result, err))
                notes = [note for note in result["data"]["notes"] if "node loss" in note]
                if layout.name == "kubernetes-two-nodes":
                    self.assertEqual(notes, [])
                else:
                    self.assertTrue(notes, result["data"]["notes"])

    def test_plan_names_each_site_value_left_unset(self):
        layout = layouts.BY_NAME["kubernetes-two-nodes"]
        settings = layouts.synthetic(layout)
        unset = {**settings, "spec.engines.nodes[2].node": PLACEHOLDER}
        path = self.work / "unset.yaml"
        path.write_text(yaml.safe_dump(layouts.fill(layouts.document(layout), unset)))
        code, result, _ = self.plan_file(path)
        self.assertEqual(code, 2)
        self.assertIn(
            "spec.engines.nodes[2].node still holds CHANGE-ME", result["errors"][0]["message"]
        )

    def test_each_layouts_chart_values_with_its_fleet_meet_the_chart_schema(self):
        schema = json.loads(crd_schema.chart_values_schema())
        released = release_artifacts.stamp_values(
            (ROOT / "deploy/helm/narwhal/values.yaml").read_text(),
            "ghcr.io/athrael-soju/narwhal@sha256:" + "0" * 64,
        )
        defaults = yaml.safe_load(released)
        for layout in layouts.KUBERNETES:
            with self.subTest(layout=layout.name):
                values = layouts.filled_values(layout, layouts.synthetic(layout))
                self.assertEqual(chart_schema.errors(merged(defaults, values), schema), [])
                unfilled = merged(
                    merged(defaults, layouts.document(layout, layouts.VALUES)), SET_FILE
                )
                self.assertEqual(
                    sorted(placeholders.paths(unfilled)),
                    [
                        "monitoring.grafana.image",
                        "monitoring.prometheus.image",
                        "state.storageClassName",
                    ],
                )


class SshLayoutTests(unittest.TestCase):
    """Each SSH layout, its placeholders set, against the deployment tests' faked hosts."""

    deploy = test_deploy.DeployTests.deploy

    def setUp(self):
        test_deploy.DeployTests.setUp(self)
        # The workstation files the layout names, relative to the directory deploy runs in.
        config = self.root / "config"
        config.mkdir()
        shutil.copy(self.env["NARWHAL_SSH_KNOWN_HOSTS"], config / "ssh.known_hosts")
        secrets_file = config / "fleet-secrets.yaml"
        secrets_file.write_text(
            f"routerToken: {secrets.token_hex(32)}\nengineKey: {secrets.token_hex(32)}\n"
        )
        os.chmod(secrets_file, 0o600)

    def settings(self) -> dict[str, Any]:
        return {
            "spec.engines.image": self.env["NARWHAL_ENGINE_IMAGE"],
            "spec.engines.model.name": "served-model",
            "spec.engines.model.treeSha256": self.env["NARWHAL_MODEL_TREE_SHA256"],
            "spec.engines.nodes[].fabricInterface": "fabric0",
            "spec.engines.nodes[].rdma.gidIndex": 0,
            "spec.engines.nodes[].rdma.roceMode": "infiniband",
            "NARWHAL_TRANSFER_NET_DEVICES": "hca0:1",
            "NARWHAL_TRANSFER_DEVICES": '["/dev/infiniband/uverbs0"]',
            "spec.ssh.hosts[0].destination": "deploy@h1",
            "spec.ssh.hosts[1].destination": "deploy@h2",
            "spec.ssh.hosts[2].destination": "deploy@h3",
            "spec.ssh.router.url": "http://192.0.2.10:8000",
            "spec.ssh.standby.url": "http://192.0.2.11:8000",
            "spec.ssh.loadBalancer.url": "http://192.0.2.10:8080",
            "spec.ssh.package.wheel": self.env["NARWHAL_WHEEL"],
            "spec.ssh.package.wheelSha256": self.env["NARWHAL_WHEEL_SHA256"],
            "spec.ssh.package.requirements": self.env["NARWHAL_REQUIREMENTS"],
            "spec.ssh.package.requirementsSha256": self.env["NARWHAL_REQUIREMENTS_SHA256"],
            "spec.ssh.modelDir": self.env["NARWHAL_MODEL_DIR"],
            "spec.ssh.runDir": self.env["NARWHAL_RUN_DIR"],
            "spec.slo.ttftS": "4",
            "spec.slo.tpotS": "0.1",
        }

    def test_each_layout_with_its_site_values_set_passes_plan(self):
        for layout in layouts.LAYOUTS:
            if layout.kubernetes:
                continue
            with self.subTest(layout=layout.name):
                path = self.root / f"{layout.name}.yaml"
                filled = layouts.fill(layouts.document(layout), self.settings())
                path.write_text(yaml.safe_dump(filled))
                code, result = self.deploy("plan", "--fleet", str(path))
                self.assertEqual(code, 0, (result, self.stderr.getvalue()))

    def test_plan_refuses_the_layout_as_shipped_naming_each_site_value(self):
        layout = layouts.BY_NAME["ssh-two-hosts"]
        code, result = self.deploy(
            "plan", "--fleet", str(layouts.DIRECTORY / layout.name / "fleet.yaml")
        )
        self.assertEqual(code, 2)
        messages = " ".join(error["message"] for error in result["errors"])
        for path in ("spec.ssh.hosts[2].destination", "spec.ssh.standby.url", "spec.slo.ttftS"):
            self.assertIn(path, messages)
        self.assertTrue(
            re.search(r"spec\.engines\.launch entry NARWHAL_TRANSFER_DEVICES", messages)
        )


if __name__ == "__main__":
    unittest.main()
