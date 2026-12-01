"""The fleet and Secrets files that init writes stay out of git and out of the Docker context."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

from narwhal.deployment.cli import RUNS
from narwhal.deployment.deploy_init import FLEET_FILE, secrets_path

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

# What narwhal deploy writes in the working directory by default, and the known-hosts file the
# getting-started pages write beside it.
DEFAULTS = (
    FLEET_FILE,
    secrets_path(Path(FLEET_FILE)).as_posix(),
    f"{RUNS.as_posix()}/<fleet>/router-token",
    "ssh.known_hosts",
)


def ignored(path: str) -> bool:
    found = subprocess.run(["git", "check-ignore", "--no-index", "-q", path], cwd=ROOT, check=False)
    return found.returncode == 0


def docker_ignored(path: str) -> bool:
    """Return whether `.dockerignore` keeps `path` out of the build context.

    A pattern excludes a path, or a directory with everything below it. A later `!` pattern
    includes it again.
    """
    candidates = [path, *(parent.as_posix() for parent in PurePosixPath(path).parents)]
    excluded = False
    for line in (ROOT / ".dockerignore").read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        pattern = line.removeprefix("!").rstrip("/")
        if any(fnmatchcase(candidate, pattern) for candidate in candidates):
            excluded = not line.startswith("!")
    return excluded


@unittest.skipUnless(shutil.which("git") and (ROOT / ".git").exists(), "needs a git checkout")
class SecretsIgnoredTests(unittest.TestCase):
    def test_every_fleet_file_init_writes_and_its_secrets_are_ignored(self):
        for out in OUTPUTS:
            secrets = secrets_path(Path(out)).as_posix()
            with self.subTest(out=out):
                self.assertTrue(ignored(out), out)
                self.assertTrue(ignored(secrets), secrets)

    @unittest.skipUnless(
        (ROOT / ".dockerignore").is_file(), "the source distribution holds no image build files"
    )
    def test_the_files_deploy_writes_by_default_stay_out_of_git_and_the_docker_context(self):
        for path in DEFAULTS:
            with self.subTest(path=path):
                self.assertTrue(ignored(path), path)
                self.assertTrue(docker_ignored(path), path)

    def test_the_examples_stay_tracked(self):
        for path in TRACKED:
            with self.subTest(path=path):
                self.assertFalse(ignored(path), path)


if __name__ == "__main__":
    unittest.main()
