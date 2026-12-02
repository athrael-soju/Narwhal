import subprocess
import unittest

import yaml

from narwhal.deployment.spec.fleet_resource import crd
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from tests.deployment.chart_fixtures import defaults
from tests.deployment.chart_rendering import CHART, ROOT
from tests.tools import HELM, needs_helm

CRDS = CHART / "crds"


class Directory(unittest.TestCase):
    def test_the_chart_holds_one_crd_as_plain_yaml(self):
        [path] = sorted(CRDS.iterdir())
        self.assertEqual(path.name, f"{fleet_resource.PLURAL}.yaml")
        text = path.read_text()
        self.assertNotIn("{{", text)
        self.assertEqual(yaml.safe_load(text), crd.crd())

    def test_the_crd_names_no_release_and_carries_its_schema_digest(self):
        metadata = yaml.safe_load((CRDS / f"{fleet_resource.PLURAL}.yaml").read_text())["metadata"]
        self.assertEqual(metadata["labels"], fleet_resource.CRD_LABELS)
        self.assertEqual(
            metadata["annotations"], {fleet_resource.SCHEMA_SHA256: crd.schema_digest()}
        )

    def test_no_crd_chart_remains(self):
        self.assertEqual(sorted(p.name for p in (ROOT / "deploy" / "helm").iterdir()), ["narwhal"])
        self.assertFalse((CHART / "templates" / f"{fleet_resource.PLURAL}.yaml").exists())


@needs_helm
class Rendering(unittest.TestCase):
    def render(self, *flags: str) -> list[dict]:
        assert HELM is not None
        output = subprocess.run(
            [HELM, "template", "narwhal", str(CHART), "--namespace", "example", *flags, "-f", "-"],
            input=yaml.safe_dump(defaults()),
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        return [document for document in yaml.safe_load_all(output) if document]

    def test_an_install_applies_the_crd_before_the_templates(self):
        documents = self.render("--include-crds")
        self.assertEqual(documents[0], crd.crd())
        crds = [d for d in documents if d["kind"] == "CustomResourceDefinition"]
        self.assertEqual(crds, [crd.crd()])

    def test_the_templates_render_no_crd(self):
        kinds = {document["kind"] for document in self.render()}
        self.assertNotIn("CustomResourceDefinition", kinds)
        self.assertNotIn(fleet_resource.KIND, kinds)


if __name__ == "__main__":
    unittest.main()
