"""Every module an image, the chart or a deploy stage runs with `python -m` keeps its path."""

from __future__ import annotations

import importlib
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# The modules images, the chart and the deploy stages start; renaming one breaks a released image.
ENTRYPOINTS = (
    "narwhal.cli",
    "narwhal.gateway.cli",
    "narwhal.observability.stack.start.cli",
    "narwhal.deployment.kubernetes_controller",
    "narwhal.deployment.attestation_contract.cli",
    "narwhal.deployment.host_http",
    "narwhal.deployment.host_image",
    "narwhal.deployment.kubernetes_gate",
    "narwhal.deployment.launch_engine.checkpoint",
    "narwhal.deployment.load_trial",
    "narwhal.deployment.model_fetch",
)
STRING_FORM = re.compile(r"python3?(?: -[A-Za-z]+)* -m (narwhal(?:\.\w+)+)")
LIST_FORM = re.compile(r"""["']-m["'],\s*["'](narwhal(?:\.\w+)+)["']""")


def referenced() -> set[str]:
    """Return every `narwhal` module the source, the chart and the docs run with `python -m`."""
    found: set[str] = set()
    for directory in ("src", "deploy", "docs"):
        for path in (ROOT / directory).rglob("*"):
            if path.suffix not in (".py", ".yaml", ".tpl", ".sh", ".md") or not path.is_file():
                continue
            text = path.read_text(errors="replace")
            found.update(STRING_FORM.findall(text))
            found.update(LIST_FORM.findall(text))
    return found


class ModuleEntrypointTests(unittest.TestCase):
    def test_each_entrypoint_imports_and_runs_as_a_script(self) -> None:
        for name in ENTRYPOINTS:
            with self.subTest(module=name):
                module = importlib.import_module(name)
                source = Path(str(module.__file__)).read_text()
                self.assertIn('if __name__ == "__main__":', source)

    def test_every_python_m_reference_names_an_entrypoint(self) -> None:
        self.assertLessEqual(referenced(), set(ENTRYPOINTS))
