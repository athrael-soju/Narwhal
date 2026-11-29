"""The fleet files and Secrets files the getting-started pages have init write stay out of git."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

from narwhal.deployment.deploy_init import secrets_path

ROOT = Path(__file__).resolve().parents[2]

# The --out paths the getting-started pages pass to narwhal deploy init, and the second
# layout's paths when the first layout's files are kept.
OUTPUTS = (
    "config/fleet.yaml",
    "config/fleet.two-hosts.yaml",
    "config/helm/fleet.yaml",
    "config/helm/fleet-two-nodes.yaml",
)

TRACKED = ("config/fleet.example.yaml", "config/fleet-secrets.example.yaml")


def ignored(path: str) -> bool:
    found = subprocess.run(["git", "check-ignore", "--no-index", "-q", path], cwd=ROOT, check=False)
    return found.returncode == 0


@unittest.skipUnless(shutil.which("git") and (ROOT / ".git").exists(), "needs a git checkout")
class SecretsIgnoredTests(unittest.TestCase):
    def test_every_fleet_file_init_writes_and_its_secrets_are_ignored(self):
        for out in OUTPUTS:
            secrets = secrets_path(Path(out)).as_posix()
            with self.subTest(out=out):
                self.assertTrue(ignored(out), out)
                self.assertTrue(ignored(secrets), secrets)

    def test_the_examples_stay_tracked(self):
        for path in TRACKED:
            with self.subTest(path=path):
                self.assertFalse(ignored(path), path)


if __name__ == "__main__":
    unittest.main()
