import os
import re
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from tests import tools

ROOT = Path(__file__).resolve().parents[2]
RULE = re.compile(r"^([A-Za-z][\w.-]*):(?!=)([^=]*)$")


def prerequisites(makefile: str) -> dict[str, list[str]]:
    """Return each Makefile target and the targets it names as prerequisites."""
    rules: dict[str, list[str]] = {}
    for line in makefile.splitlines():
        if match := RULE.match(line):
            names = [name for name in match[2].split() if not name.startswith("$(")]
            rules.setdefault(match[1], []).extend(names)
    return rules


def closure(rules: dict[str, list[str]], target: str) -> set[str]:
    """Return `target` and every target it depends on."""
    found, pending = set(), [target]
    while pending:
        name = pending.pop()
        if name not in found:
            found.add(name)
            pending += rules.get(name, [])
    return found


class CheckTargetTests(unittest.TestCase):
    def test_make_check_runs_every_target_the_checks_job_runs(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
        steps = workflow["jobs"]["checks"]["steps"]
        ran = {
            target
            for step in steps
            for target in re.findall(r"\bmake\s+([\w-]+)", step.get("run", ""))
        }
        self.assertIn("check", ran)
        checked = closure(prerequisites((ROOT / "Makefile").read_text()), "check")
        self.assertEqual(ran - checked, set())
        self.assertLessEqual({"chart-check", "docs-build", "unit"}, checked)

    def test_the_checks_job_requires_helm_and_promtool(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
        runs = [step.get("run", "") for step in workflow["jobs"]["checks"]["steps"]]
        self.assertIn("make check VENV_PYTHON=python REQUIRE_TOOLS=helm,promtool", runs)

    def test_a_check_that_requires_helm_fails_without_it(self):
        class Charted(unittest.TestCase):
            def test_render(self):
                pass

        with (
            patch.object(tools, "HELM", None),
            patch.dict(os.environ, {tools.REQUIRE: "promtool,helm"}),
        ):
            required = tools.needs_helm(Charted)
        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromTestCase(required).run(result)
        self.assertEqual(len(result.errors), 1)
        self.assertIn(tools.NO_HELM, result.errors[0][1])

        class Skipped(unittest.TestCase):
            def test_render(self):
                pass

        with patch.object(tools, "HELM", None), patch.dict(os.environ, {tools.REQUIRE: ""}):
            skipped = tools.needs_helm(Skipped)
        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromTestCase(skipped).run(result)
        self.assertEqual([reason for _, reason in result.skipped], [tools.NO_HELM])


if __name__ == "__main__":
    unittest.main()
