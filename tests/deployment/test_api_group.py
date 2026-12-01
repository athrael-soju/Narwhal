"""The `NarwhalFleet` API group has one definition, `contracts.API_GROUP`.

Code, the generated chart files and the reference tables derive every name in the group from it.
A page or example file may state the group where a reader types it, and each such literal equals
the definition. A child interpreter set to another group renders the CRD, the chart and the
controller's objects with that group alone.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml

from narwhal import contracts
from narwhal.deployment import (
    fleet_resource,
    kubernetes_cli,
    kubernetes_controller,
    kubernetes_export,
    kubernetes_fleet,
    kubernetes_objects,
    kubernetes_target,
)
from narwhal.deployment.launch_engine import kubernetes as launch_kubernetes
from narwhal.runtime import kubernetes_lease
from tests.deployment import chart_fixtures
from tests.deployment.test_helm_chart import CHART, HELM, ROOT

GROUP = contracts.API_GROUP
# Another group, under RFC 2606's example.org, that holds no part of GROUP.
OTHER = "narwhal.example.org"
# The modules whose constants name the fleet, its labels, annotations, Leases and conditions.
MODULES: tuple[ModuleType, ...] = (
    fleet_resource,
    kubernetes_cli,
    kubernetes_controller,
    kubernetes_export,
    kubernetes_fleet,
    kubernetes_objects,
    kubernetes_target,
    launch_kubernetes,
    kubernetes_lease,
)
# The files that hold the group's value: the definition, and what crd_schema.py generates.
DEFINITION = ROOT / "src" / "narwhal" / "contracts.py"
GENERATED = (
    CHART / "crds" / f"{fleet_resource.PLURAL}.yaml",
    CHART / "templates" / "_group.tpl",
    CHART / "templates" / "_fleet.tpl",
)
SOURCE_SUFFIXES = {".py", ".yaml", ".yml", ".json", ".tpl", ".toml", ".txt", ".sh", ".cfg"}
# The pages and example files a reader copies the group from.
PROSE = (
    ROOT / "README.md",
    ROOT / "CONTRIBUTING.md",
    CHART / "README.md",
)
PROSE_TREES = ((ROOT / "docs", "*.md"), (ROOT / "config", "*.y*ml"), (ROOT / "deploy/layouts", "*"))
# A DNS subdomain of two or more labels, and one of three or more. After a prefix such as
# `controller.`, two labels alone also match dotted names that are no group.
LABEL = r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?"
DNS = rf"{LABEL}(?:\.{LABEL})+"
SUBDOMAIN = rf"{LABEL}(?:\.{LABEL}){{2,}}(?![\w.-])"


def strings(value: Any) -> Iterator[str]:
    """Yield every string in a constant, through tuples, lists, sets and mappings."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (tuple, list, set, frozenset)):
        for item in value:
            yield from strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from strings(key)
            yield from strings(item)


def constants(group: str) -> set[str]:
    """Return the module constants of `MODULES` that hold `group`."""
    return {
        text
        for module in MODULES
        for value in vars(module).values()
        for text in strings(value)
        if group in text
    }


def keys() -> set[str]:
    """Return the names Narwhal writes under the group, such as `gate` in `<group>/gate`."""
    prefix = f"{GROUP}/"
    names = {text.removeprefix(prefix) for text in constants(GROUP) if text.startswith(prefix)}
    names.discard(fleet_resource.VERSION)
    return {name for name in names if re.fullmatch(r"[a-z0-9][-a-z0-9]*", name)}


def contexts() -> re.Pattern[str]:
    """Return the pattern of a group a page states, captured in one of the groups `a` to `d`.

    The forms are an apiVersion beside `kind: NarwhalFleet`, a key in `keys()`, the CRD,
    controller Lease and stage condition names, and the words "API group".
    """
    prefixes = {
        fleet_resource.CRD_NAME.removesuffix(GROUP),
        fleet_resource.CONTROLLER_LEASE.removesuffix(GROUP),
        fleet_resource.STAGE_CONDITION.removesuffix(f"{GROUP}/"),
    }
    names = "|".join(sorted(map(re.escape, keys()), key=len, reverse=True))
    kind = rf"/{fleet_resource.VERSION}[\s\"`',]*kind:[\s\"]*{fleet_resource.KIND}\b"
    forms = (
        rf"(?<![\w.-])(?P<a>{DNS}){kind}",
        rf"(?<![\w.-])(?P<b>{DNS})/(?:{names})(?![\w-])",
        rf"(?<![\w.-])(?:{'|'.join(map(re.escape, sorted(prefixes)))})"
        rf"(?P<c>{SUBDOMAIN}|{re.escape(GROUP)}(?![\w.-]))",
        rf"API group `(?P<d>{DNS})`",
    )
    return re.compile("|".join(forms))


def stated(text: str) -> Iterator[tuple[str, int, int]]:
    """Yield each group a page states, with its start and end."""
    for match in contexts().finditer(text):
        name = next(group for group in "abcd" if match.group(group) is not None)
        yield match.group(name), match.start(name), match.end(name)


def prose() -> list[Path]:
    paths = [path for path in PROSE if path.is_file()]
    for root, pattern in PROSE_TREES:
        paths += sorted(path for path in root.rglob(pattern) if path.is_file())
    return paths


class OneDefinition(unittest.TestCase):
    def test_the_group_is_written_once_in_code_tools_tests_and_the_chart(self):
        found = []
        for root in (ROOT / "src", ROOT / "tools", ROOT / "tests", CHART):
            for path in root.rglob("*"):
                # A golden file holds what a tool once printed, whatever group it named.
                if (
                    path.suffix not in SOURCE_SUFFIXES
                    or "golden" in path.parts
                    or path in GENERATED
                    or path == DEFINITION
                ):
                    continue
                if GROUP in path.read_text(errors="replace"):
                    found.append(str(path.relative_to(ROOT)))
        self.assertEqual(found, [], f"derive these from contracts.API_GROUP: {found}")
        self.assertEqual(DEFINITION.read_text().count(f'"{GROUP}"'), 1)

    def test_every_name_in_the_group_derives_from_the_definition(self):
        self.assertIs(fleet_resource.GROUP, GROUP)
        self.assertEqual(fleet_resource.API_VERSION, f"{GROUP}/{fleet_resource.VERSION}")
        self.assertEqual(fleet_resource.CRD_NAME, f"{fleet_resource.PLURAL}.{GROUP}")
        self.assertGreaterEqual(
            keys(),
            {"placement", "gate", "checked-launch", "attestation-port", "held-engines"},
        )


class StatedGroups(unittest.TestCase):
    def test_each_group_a_page_states_is_the_definition(self):
        for path in prose():
            text = path.read_text()
            for name, start, _ in stated(text):
                line = text.count("\n", 0, start) + 1
                with self.subTest(f"{path.relative_to(ROOT)}:{line}"):
                    self.assertEqual(name, GROUP)

    def test_every_literal_of_the_group_is_in_a_form_the_test_reads(self):
        pages = 0
        for path in prose():
            text = path.read_text()
            spans = [(start, end) for _, start, end in stated(text)]
            for match in re.finditer(re.escape(GROUP), text):
                line = text.count("\n", 0, match.start()) + 1
                with self.subTest(f"{path.relative_to(ROOT)}:{line}"):
                    self.assertIn((match.start(), match.end()), spans)
            pages += bool(spans)
        self.assertGreater(pages, 1)

    def test_a_stale_group_on_a_page_is_found(self):
        for text in (
            f"apiVersion: {OTHER}/{fleet_resource.VERSION}\nkind: {fleet_resource.KIND}\n",
            f"the `{OTHER}/gate` label",
            f"kubectl delete crd {fleet_resource.PLURAL}.{OTHER}",
            f"the Lease `controller.{OTHER}`",
            f"typed `stage.{OTHER}/<stage>`",
            f"The API group `{OTHER}` is",
        ):
            with self.subTest(text):
                self.assertEqual([name for name, _, _ in stated(text)], [OTHER])
        for text in ("apiVersion: apps/v1", "`kubernetes.io/hostname`", "`nvidia.com/gpu`"):
            with self.subTest(text):
                self.assertEqual(list(stated(text)), [])


# Run in a child interpreter: set the group before any module derives a name from it, then print
# what the generators and the controller's builders make.
CHILD = """
import json, sys
from narwhal import contracts
contracts.API_GROUP = sys.argv[1]
from tests.deployment.test_api_group import built
print(json.dumps(built()))
"""


def built() -> dict[str, Any]:
    """Return the generated chart files, the CRD, the reference tables and the derived objects."""
    from tests.deployment.test_kubernetes_objects import INPUTS, OWNER, everything, fleet
    from tools.maintenance import crd_schema, fleet_reference_doc

    placement = {f"engine-{n}": "node-a" for n in range(1, int(INPUTS["engines"]["count"]) + 1)}
    return {
        "group": fleet_resource.GROUP,
        "files": {
            str(path.relative_to(CHART)): render()
            for path, render in crd_schema.FILES.items()
            if path.suffix in {".yaml", ".tpl"}
        },
        "crd": fleet_resource.crd(),
        "tables": fleet_reference_doc.tables(),
        "objects": [
            *everything(),
            *kubernetes_objects.engines(fleet(), INPUTS["engines"], placement),
            kubernetes_objects.sidecar_targets(fleet(), ["engine-1.engines.example.svc:9001"]),
            kubernetes_objects.generated_secret(OWNER, "narwhal-router-token", "token", "x"),
        ],
        "conditions": [fleet_resource.stage_condition(stage) for stage in fleet_resource.STAGES],
        "constants": sorted(constants(fleet_resource.GROUP)),
    }


class AnotherGroup(unittest.TestCase):
    """The definition set to `OTHER` reaches every name derived from it, and GROUP reaches none."""

    result: dict[str, Any]

    @classmethod
    def setUpClass(cls):
        environment = dict(os.environ)
        environment["PYTHONPATH"] = os.pathsep.join(
            [str(ROOT / "src"), str(ROOT), environment.get("PYTHONPATH", "")]
        )
        output = subprocess.run(
            [sys.executable, "-c", CHILD, OTHER],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        cls.result = json.loads(output.splitlines()[-1])

    def assert_only_other(self, text: str) -> None:
        self.assertIn(OTHER, text)
        self.assertNotIn(GROUP, text)

    def test_the_child_derives_from_the_other_group(self):
        self.assertEqual(self.result["group"], OTHER)
        self.assertNotIn(OTHER, GROUP)

    def test_the_crd_and_the_reference_tables_carry_the_other_group(self):
        crd = self.result["crd"]
        self.assertEqual(crd["spec"]["group"], OTHER)
        self.assertEqual(crd["metadata"]["name"], f"{fleet_resource.PLURAL}.{OTHER}")
        self.assert_only_other(json.dumps(crd))
        self.assert_only_other(self.result["tables"])
        for text in self.result["files"].values():
            self.assert_only_other(text)

    def test_the_controller_names_and_objects_carry_the_other_group(self):
        self.assertTrue(self.result["constants"])
        for text in self.result["constants"]:
            self.assertNotIn(GROUP, text)
        self.assertEqual(
            {condition.rsplit("/", 1)[0] for condition in self.result["conditions"]},
            {f"stage.{OTHER}"},
        )
        objects = self.result["objects"]
        self.assert_only_other(json.dumps(objects))
        owners = {
            reference["apiVersion"]
            for document in objects
            for reference in document["metadata"].get("ownerReferences", [])
        }
        self.assertEqual(owners, {f"{OTHER}/{fleet_resource.VERSION}"})
        gates = {
            gate["name"]
            for document in objects
            for gate in document.get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("schedulingGates", [])
        }
        self.assertEqual(gates, {f"{OTHER}/placement"})

    @unittest.skipUnless(HELM, "needs helm")
    def test_the_chart_renders_the_other_group(self):
        assert HELM is not None
        with tempfile.TemporaryDirectory() as directory:
            chart = Path(directory) / "narwhal"
            shutil.copytree(CHART, chart)
            for path, text in self.result["files"].items():
                (chart / path).write_text(text)
            command = [HELM, "template", "fleet", str(chart), "--namespace", "example"]
            for values in (chart_fixtures.values(), chart_fixtures.cluster_monitoring()):
                rendered = subprocess.run(
                    [*command, "--include-crds", "-f", "-"],
                    input=json.dumps(values),
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout
                self.assert_only_other(rendered)
                documents = [d for d in yaml.safe_load_all(rendered) if d]
                groups = {
                    group
                    for document in documents
                    if document["kind"] in {"Role", "ClusterRole"}
                    for rule in document["rules"]
                    for group in rule.get("apiGroups", [])
                }
                self.assertIn(OTHER, groups)
                names = {
                    name
                    for document in documents
                    if document["kind"] in {"Role", "ClusterRole"}
                    for rule in document["rules"]
                    for name in rule.get("resourceNames", [])
                }
                self.assertLessEqual(
                    {f"{fleet_resource.PLURAL}.{OTHER}", f"controller.{OTHER}"}, names
                )


if __name__ == "__main__":
    unittest.main()
