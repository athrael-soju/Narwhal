"""The NarwhalFleet reference page, whose field tables come from the CRD schema."""

import unittest

from narwhal.deployment import fleet_resource, fleet_spec
from tools.maintenance import fleet_reference_doc


class FleetReferenceDocTests(unittest.TestCase):
    def test_the_page_holds_the_tables_of_the_schema(self):
        text = fleet_reference_doc.PAGE.read_text()
        self.assertEqual(
            fleet_reference_doc.render(text),
            text,
            "run tools/maintenance/fleet_reference_doc.py after changing fleet_resource.SCHEMA",
        )

    def test_every_field_of_the_schema_has_a_row(self):
        tables = fleet_reference_doc.tables()
        for part in ("spec", "status"):
            node = fleet_resource.SCHEMA["properties"][part]
            for field, _, _ in fleet_reference_doc.rows(node, part):
                with self.subTest(field=field):
                    self.assertIn(f"| `{field}` |", tables)
        self.assertIn("| `spec.timeouts.stages.<stage>` |", tables)
        for stage in fleet_resource.TIMEOUT_STAGES:
            self.assertNotIn(f"`spec.timeouts.stages.{stage}`", tables)

    def test_a_changed_schema_makes_the_page_stale(self):
        text = fleet_reference_doc.PAGE.read_text()
        description = fleet_resource.SCHEMA["properties"]["spec"]["properties"]["until"]
        original = description["description"]
        try:
            description["description"] = "A changed description"
            self.assertNotEqual(fleet_reference_doc.render(text), text)
        finally:
            description["description"] = original

    def test_the_page_states_the_group_and_that_the_version_will_change(self):
        text = fleet_reference_doc.PAGE.read_text()
        self.assertIn(f"The API group `{fleet_resource.GROUP}` is a domain the project holds", text)
        self.assertIn(f"`{fleet_resource.VERSION}` will change before", text)
        self.assertIn(f"apiVersion: {fleet_resource.API_VERSION}", text)


class TargetTests(unittest.TestCase):
    def test_each_field_names_its_target_and_when_it_is_required(self):
        tables = fleet_reference_doc.tables()
        for field, target, required in (
            ("spec.ssh", "SSH", "SSH"),
            ("spec.ssh.knownHosts", "SSH", "Yes"),
            ("spec.engines.modelVolume", "Kubernetes", "Kubernetes"),
            # The controller generates the Secret, derives the nodes and pins the tree.
            ("spec.controlTokenSecret", "Kubernetes", ""),
            ("spec.engines.nodeCount", "Kubernetes", ""),
            ("spec.images.host", "Kubernetes", ""),
            ("spec.release.manifestSha256", "Both", "Yes"),
            ("spec.engines.image", "Both", "SSH"),
            ("spec.engines.model.treeSha256", "Both", "SSH"),
            ("spec.serving.maxAttempts", "Both", ""),
        ):
            with self.subTest(field):
                self.assertIn(f"| `{field}` | ", tables)
                row = next(
                    line for line in tables.splitlines() if line.startswith(f"| `{field}` |")
                )
                self.assertEqual(row.split(" | ")[2:4], [target, required])

    def test_a_field_with_a_default_states_it(self):
        tables = fleet_reference_doc.tables()
        row = next(
            line
            for line in tables.splitlines()
            if line.startswith("| `spec.profiling.warmupRequests` |")
        )
        self.assertIn("Default `2`.", row)


class MappingTests(unittest.TestCase):
    def test_the_upgrade_page_holds_the_mapping(self):
        text = fleet_reference_doc.MAPPING_PAGE.read_text()
        self.assertEqual(
            fleet_reference_doc.render_mapping(text),
            text,
            "run tools/maintenance/fleet_reference_doc.py after changing fleet_spec.MAPPING",
        )

    def test_every_row_and_the_overlays_appear(self):
        table = fleet_reference_doc.mapping()
        self.assertEqual(len(table.splitlines()), 2 + len(fleet_spec.MAPPING) + 1)
        self.assertIn("| `NARWHAL_TTFT_S` | `spec.slo.ttftS` |", table)
        self.assertIn("`spec.controller`, `spec.serving` and `spec.recovery`", table)
