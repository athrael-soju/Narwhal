import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

FAKE = """#!/bin/sh
printf '%s %s\\n' "$(basename "$0")" "$*" >> "$LOG"
if [ "$1 $2 $3" = "-m pip --version" ] && [ -z "$PIP" ]; then
  echo "No module named pip" >&2
  exit 1
fi
"""


@unittest.skipUnless(shutil.which("make"), "needs make")
class VenvInstallTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.bin = Path(folder.name)
        self.log = self.bin / "log"
        for name in ("python", "uv"):
            (self.bin / name).write_text(FAKE)
            (self.bin / name).chmod(0o755)

    def make(self, target: str, *, pip: bool) -> list[str]:
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "LOG": str(self.log),
            **({"PIP": "1"} if pip else {}),
        }
        python = self.bin / "python"
        result = subprocess.run(
            ["make", "--no-print-directory", "-C", str(ROOT), target, f"VENV_PYTHON={python}"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self.log.read_text().splitlines()
        self.log.unlink()
        return lines

    def test_a_venv_without_pip_installs_with_uv(self):
        python = self.bin / "python"
        for target, extra in (("docs-setup", "docs"), ("sync", "dev")):
            with self.subTest(target=target):
                self.assertEqual(
                    self.make(target, pip=False),
                    [
                        "python -m pip --version",
                        f"uv pip install --python {python} -e .[{extra}] -c constraints-dev.txt"
                        " --build-constraint constraints-dev.txt",
                    ],
                )

    def test_a_venv_with_pip_installs_only_the_hashed_pins(self):
        for target, extra in (("docs-setup", "docs"), ("sync", "dev")):
            with self.subTest(target=target):
                self.assertEqual(
                    self.make(target, pip=True),
                    [
                        "python -m pip --version",
                        "python tools/maintenance/install_pinned.py --project ."
                        f" --extras {extra} --editable",
                    ],
                )


@unittest.skipUnless(shutil.which("make"), "needs make")
class ReleaseDryRunTargetTests(unittest.TestCase):
    def test_the_dry_run_runs_in_the_project_interpreter(self):
        # release_dry_run.py loads every backend to write the manifest, so it needs the package and
        # its dependencies, which only the project interpreter holds.
        result = subprocess.run(
            [
                "make",
                "--dry-run",
                "--no-print-directory",
                "-C",
                str(ROOT),
                "release-dry-run",
                "PYTHON=/opt/system/python3",
                "VENV_PYTHON=/opt/project/python",
                "RELEASE_TOOLS=/opt/tools",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "/opt/project/python tools/maintenance/release_dry_run.py --tools /opt/tools",
            result.stdout.splitlines(),
        )
