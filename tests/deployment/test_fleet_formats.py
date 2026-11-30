"""`plan` checks the format of every SSH fleet field before it reaches a host.

The fleet schema gives most fields a pattern of their own. A few take any printable text, and
for those the schema checks nothing: a stage would be the first to parse the value, minutes
into a run. Each such field is read from the schema here, so a field added later is checked
without a list to keep. Given a value of no format at all, either `plan` refuses it on the
workstation, naming the field, or the field is free text for the reason `FREE_TEXT` states.
"""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from narwhal.deployment import deploy, fleet_resource, fleet_spec
from narwhal.deployment.deploy import InputError
from tests.deployment import fleet_files
from tests.deployment.deploy_hosts import environment

# The patterns that bar control characters and nothing else.
ANY_TEXT = (fleet_resource._PRINTABLE, fleet_resource._PATH)
# No address, URL, absolute path or existing file, and printable, so the schema takes it.
SHAPELESS = "]] no/format: at, all [["
# The fields that take any printable text by design, and why.
FREE_TEXT = {
    "spec.engines.model.name": "the served model name is the operator's to choose",
    "spec.engines.launch[].value": "the variable the entry names gives the value its format",
    "spec.ssh.modelCache": "any workstation path will do: the model stage creates it",
}
# An item of each list a field lies in, for a fleet that has none.
ITEMS: dict[str, dict[str, Any]] = {
    "spec.ssh.engines[]": {"engine": 1},
    "spec.engines.launch[]": {"name": "NARWHAL_KV_CACHE_GB"},
}


def any_text_fields() -> list[str]:
    """Each string field the SSH target reads whose pattern bars control characters only."""
    kubernetes = [
        path for path, target in fleet_resource.TARGET_ONLY.items() if target == "Kubernetes"
    ]
    found = []

    def walk(node: dict, path: str) -> None:
        if any(path == prefix or path.startswith(f"{prefix}.") for prefix in kubernetes):
            return
        if node.get("type") == "object":
            for name, child in node.get("properties", {}).items():
                walk(child, f"{path}.{name}")
        elif node.get("type") == "array":
            walk(node["items"], f"{path}[]")
        elif node.get("type") == "string" and node.get("pattern") in ANY_TEXT:
            found.append(path)

    walk(fleet_resource.SCHEMA["properties"]["spec"], "spec")
    return found


def put(document: dict, field: str, value: str) -> None:
    """Set `field` of `document`, in the first item of each list on its path."""
    node: Any = document
    names = field.split(".")
    for depth, name in enumerate(names[:-1]):
        key, listed = name.removesuffix("[]"), name.endswith("[]")
        if listed:
            where = ".".join(names[: depth + 1])
            items = node.setdefault(key, [])
            if not items:
                items.append(dict(ITEMS[where]))
            node = items[0]
        else:
            node = node.setdefault(key, {})
    node[names[-1]] = value


class FormatTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        path, _ = fleet_files.write(environment(self.root), self.root / "files")
        self.document = yaml.safe_load(path.read_text())

    def problems(self, document: dict) -> list[str]:
        """Return what `plan` refuses of `document` before it reaches a host, by fleet field."""
        path = self.root / "edited.yaml"
        path.write_text(yaml.safe_dump(document))
        try:
            deploy.inputs(fleet_spec.load(path, target="ssh").env)
        except InputError as error:
            return [fleet_spec.terms(problem) for problem in error.problems]
        return []

    def test_the_fleet_the_fields_are_set_in_passes(self):
        self.assertEqual(self.problems(self.document), [])

    def test_a_value_of_no_format_is_refused_or_the_field_is_free_text(self):
        fields = any_text_fields()
        # The schema has such fields. An empty list would pass without checking any.
        self.assertIn("spec.ssh.monitoring.grafanaBindAddress", fields)
        for field in fields:
            with self.subTest(field=field):
                document = copy.deepcopy(self.document)
                put(document, field, SHAPELESS)
                found = self.problems(document)
                if field in FREE_TEXT:
                    self.assertEqual(found, [], f"{field} has a format now: drop it from FREE_TEXT")
                    continue
                name = field.rsplit(".", 1)[1]
                self.assertTrue(
                    any(name in problem for problem in found),
                    f"plan takes {SHAPELESS!r} for {field}: give it a pattern in the schema or a "
                    f"check in deploy.inputs, or state in FREE_TEXT why any text will do; "
                    f"plan said {found}",
                )

    def test_every_free_text_field_is_in_the_schema(self):
        self.assertEqual(sorted(set(FREE_TEXT) - set(any_text_fields())), [])

    def test_directories_the_hosts_bind_are_absolute(self):
        for field in ("modelDir", "runDir"):
            for value in ("models/served", "/", "/models:ro", "/models,x"):
                with self.subTest(field=field, value=value):
                    document = copy.deepcopy(self.document)
                    document["spec"]["ssh"][field] = value
                    self.assertEqual(
                        self.problems(document)[:1],
                        [
                            f"engine-1: spec.ssh.{field} {value!r} must be an absolute path "
                            "below /, without ':', ',' or a control character"
                        ],
                    )

    def test_a_ucx_port_range_runs_from_low_to_high(self):
        for value in ("9000-8000", "0-10", "60000-70000"):
            with self.subTest(value=value):
                document = copy.deepcopy(self.document)
                document["spec"]["engines"].setdefault("ports", {})["ucxTcpPortRange"] = value
                found = self.problems(document)
                self.assertTrue(
                    any(
                        f"spec.engines.ports.ucxTcpPortRange {value!r} must be a port range "
                        "LOW-HIGH, with LOW no greater than HIGH and both from 1 to 65535" in p
                        for p in found
                    ),
                    found,
                )

    def test_the_monitoring_addresses_are_addresses_or_names(self):
        monitoring = {
            "grafanaBindAddress": (
                "not an address",
                "spec.ssh.monitoring.grafanaBindAddress 'not an address' is no IP address or "
                "host name; give the address Grafana listens on",
            ),
            "prometheusListenAddress": (
                "not an address:9090",
                "spec.ssh.monitoring.prometheusListenAddress: invalid Prometheus listener "
                "'not an address:9090': 'not an address' is no IP address or host name",
            ),
            "targetsUrl": (
                "balancer.example:8080",
                "spec.ssh.monitoring.targetsUrl: metrics URL 'balancer.example:8080' requires http",
            ),
        }
        for field, (value, problem) in monitoring.items():
            with self.subTest(field=field):
                document = copy.deepcopy(self.document)
                document["spec"]["ssh"].setdefault("monitoring", {})[field] = value
                self.assertEqual(self.problems(document), [problem])
        for field, value in (
            ("grafanaBindAddress", "grafana.example"),
            ("grafanaBindAddress", "[2001:db8::7]"),
            ("prometheusListenAddress", "prometheus.example:9090"),
            ("targetsUrl", "http://192.0.2.9:8080"),
        ):
            with self.subTest(field=field, value=value):
                document = copy.deepcopy(self.document)
                document["spec"]["ssh"].setdefault("monitoring", {})[field] = value
                self.assertEqual(self.problems(document), [])


if __name__ == "__main__":
    unittest.main()
