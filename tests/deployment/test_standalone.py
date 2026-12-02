import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools/maintenance"))
import check_boundary  # noqa: E402

SOURCE = ROOT / "src/narwhal"
LOAD = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("copied", sys.argv[1])
spec.loader.exec_module(importlib.util.module_from_spec(spec))
"""


class StandaloneTests(unittest.TestCase):
    def test_standalone_modules_import_only_the_standard_library(self):
        for relative in check_boundary.STANDALONE:
            with self.subTest(module=relative):
                self.assertEqual(check_boundary.standalone_violations(SOURCE / relative), [])

    def test_a_copy_of_each_standalone_module_loads_without_site_packages(self):
        with tempfile.TemporaryDirectory() as folder:
            for index, relative in enumerate(check_boundary.STANDALONE):
                copy = Path(folder) / str(index) / Path(relative).name
                copy.parent.mkdir()
                shutil.copyfile(SOURCE / relative, copy)
                with self.subTest(module=relative):
                    result = subprocess.run(
                        [sys.executable, "-I", "-S", "-c", LOAD, str(copy)],
                        capture_output=True,
                        text=True,
                        timeout=30,
                        cwd=copy.parent,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_guard_finds_an_import_outside_the_standard_library(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "module.py"
            for source, expected in (
                ("import json\nfrom pathlib import Path\n", []),
                ("import httpx\n", ["httpx"]),
                ("def run():\n    from narwhal.contracts import FLEET\n", ["narwhal.contracts"]),
                ("from .plan import model_facts\n", [".plan"]),
            ):
                path.write_text(source)
                with self.subTest(source=source):
                    self.assertEqual(check_boundary.standalone_violations(path), expected)
