"""Shipped images, the Narwhal image and the distributions hold only pinned, tracked inputs."""

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
import zipfile
from importlib import metadata
from pathlib import Path

import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from narwhal.observability.stack.start import services
from tests import source_tree
from tools.maintenance import chart_e2e, release_dry_run
from tools.measurement import takeover_check

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "src/narwhal/observability/stack/compose.yml"
PUBLICATION = ROOT / "tools/maintenance/check_publication.py"
# <repository>:<tag>@sha256:<digest>: the tag for readers, the digest for the pull.
TAGGED_DIGEST = re.compile(r"^[^\s@]+:(?P<tag>[^\s@:/]+)@sha256:[0-9a-f]{64}$")
DIGEST = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")


def tracked() -> list[str]:
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True
    ).stdout
    return [name for name in listed.decode().split("\0") if name]


def constraint_pins() -> dict[str, str]:
    pins = {}
    for line in (ROOT / "constraints-dev.txt").read_text().splitlines():
        if line and not line.startswith("#"):
            name, version = line.split("==")
            pins[canonicalize_name(name)] = version
    return pins


class ImagePinTests(unittest.TestCase):
    def test_compose_names_the_service_images_pinned_by_tag_and_digest(self) -> None:
        compose = yaml.safe_load(COMPOSE.read_text())
        images = {name: service["image"] for name, service in compose["services"].items()}
        self.assertEqual(
            images,
            {
                "prometheus": services.PROMETHEUS_IMAGE,
                "grafana": services.GRAFANA_IMAGE,
                "renderer": services.RENDERER_IMAGE,
            },
        )
        tags = {}
        for name, image in images.items():
            pinned = TAGGED_DIGEST.match(image)
            self.assertIsNotNone(pinned, f"{name} image {image!r} has no tag and digest")
            assert pinned is not None
            tags[name] = pinned["tag"].removeprefix("v")
        self.assertEqual(tags["prometheus"], services.PROMETHEUS_VERSION)
        self.assertEqual(tags["grafana"], services.GRAFANA_VERSION)

    def test_ci_pulls_the_prometheus_image_compose_pins(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        pulls = re.findall(r"docker pull (.+)", workflow)
        self.assertTrue(pulls)
        for pull in pulls:
            self.assertIn("src/narwhal/observability/stack/compose.yml", pull)
        command = re.search(r"sed -n '([^']+)'", pulls[0])
        assert command is not None
        pulled = subprocess.run(
            ["sed", "-n", command[1], str(COMPOSE)], check=True, capture_output=True, text=True
        ).stdout.strip()
        self.assertEqual(pulled, services.PROMETHEUS_IMAGE)

    def test_every_other_shipped_image_reference_is_pinned_by_digest(self) -> None:
        references = {
            "takeover_check.DEFAULT_IMAGE": takeover_check.DEFAULT_IMAGE,
            "chart_e2e.NODE_IMAGE": chart_e2e.NODE_IMAGE,
            "chart_e2e.ENGINE_IMAGE": chart_e2e.ENGINE_IMAGE,
            "chart_e2e.HAPROXY_IMAGE": chart_e2e.HAPROXY_IMAGE,
            "release_dry_run.REGISTRY_IMAGE": release_dry_run.REGISTRY_IMAGE,
            "chart_e2e.ISTIO_PILOT_IMAGE": chart_e2e.ISTIO_PILOT_IMAGE,
            "chart_e2e.ISTIO_PROXY_IMAGE": chart_e2e.ISTIO_PROXY_IMAGE,
        }
        for name, image in references.items():
            self.assertRegex(image, DIGEST, name)
        for path in (
            ".devcontainer/devcontainer.json",
            "Dockerfile",
            "deploy/vllm-gguf/Dockerfile",
        ):
            with self.subTest(path=path):
                text = source_tree.checkout_file(path).read_text()
                if path.endswith(".json"):
                    images = [json.loads(text)["image"]]
                else:
                    images = re.findall(r"(?m)^FROM (\S+)", text)
                for number, image in enumerate(images):
                    self.assertRegex(image, DIGEST, f"{path} image {number}")

    def test_chart_requires_monitoring_images_by_digest(self) -> None:
        schema = json.loads((ROOT / "deploy/helm/narwhal/values.schema.json").read_text())
        monitoring = schema["properties"]["monitoring"]["properties"]
        for service, image in (
            ("prometheus", services.PROMETHEUS_IMAGE),
            ("grafana", services.GRAFANA_IMAGE),
        ):
            pattern = monitoring[service]["properties"]["image"]["pattern"]
            self.assertIsNone(re.match(pattern, image.split("@")[0]))
            self.assertIsNotNone(re.match(pattern, image))


class NarwhalImageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = source_tree.checkout_file("Dockerfile").read_text()

    def test_every_stage_starts_from_one_base_digest(self) -> None:
        # One Python for both images: code digests differ between Python versions.
        stages = re.findall(r"(?m)^FROM (\S+) AS (\S+)$", self.text)
        self.assertEqual([name for _, name in stages], ["build", "tools", "host", "narwhal"])
        self.assertEqual({base for base, _ in stages}, {stages[0][0]})
        self.assertRegex(stages[0][0], r"^python:3\.15-slim-trixie@sha256:[0-9a-f]{64}$")
        self.assertEqual(len(re.findall(r"(?m)^FROM ", self.text)), 4)
        # The narwhal image stays the default target.
        self.assertTrue(self.text.rstrip().endswith('CMD ["narwhal-serve", "--help"]'))

    def test_every_pip_install_uses_the_constraints(self) -> None:
        installs = re.findall(r"pip install ([^\n\\&]+)", self.text)
        self.assertEqual(len(installs), 3)
        self.assertIn("-c constraints-dev.txt", installs[0])
        self.assertIn("-c /tmp/constraints-dev.txt", installs[1])
        self.assertIn("-c /tmp/constraints-dev.txt", installs[2])
        self.assertIn("python -m build --wheel --no-isolation", self.text)
        pins = constraint_pins()
        for package in installs[0].split():
            if not package.startswith("-") and package != "constraints-dev.txt":
                self.assertIn(canonicalize_name(package), pins, package)

    def test_the_image_installs_the_gateway_extra(self) -> None:
        self.assertIn('"${wheel}[gateway]"', self.text)

    def test_both_images_run_as_uid_10001(self) -> None:
        self.assertIn("useradd --system --uid 10001 --gid 10001", self.text)
        users = re.findall(r"(?m)^USER (\S+)", self.text)
        self.assertEqual(users, ["10001:10001", "10001:10001"])
        self.assertLess(self.text.index("RUN pip install"), self.text.rindex("USER 10001"))


class ConstraintTests(unittest.TestCase):
    def test_constraints_pin_the_build_backend_and_every_runtime_dependency(self) -> None:
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())
        pins = constraint_pins()
        for requirement in project["build-system"]["requires"]:
            parsed = Requirement(requirement)
            self.assertIn(pins.get(canonicalize_name(parsed.name)), parsed.specifier, requirement)
        pending = [Requirement(item) for item in project["project"]["dependencies"]]
        seen = set()
        while pending:
            requirement = pending.pop()
            name = canonicalize_name(requirement.name)
            if name in seen or (requirement.marker and not requirement.marker.evaluate()):
                continue
            seen.add(name)
            self.assertIn(name, pins, f"constraints-dev.txt does not pin {name}")
            try:
                requires = metadata.requires(requirement.name) or []
            except metadata.PackageNotFoundError:
                continue
            for item in requires:
                child = Requirement(item)
                if not child.marker or child.marker.evaluate({"extra": ""}):
                    pending.append(child)
        self.assertIn("pydantic-core", seen)
        # The image installs the gateway extra, whose packages the constraints pin as well.
        for item in project["project"]["optional-dependencies"]["gateway"]:
            parsed = Requirement(item)
            self.assertIn(pins.get(canonicalize_name(parsed.name)), parsed.specifier, item)


class HostImageTests(unittest.TestCase):
    def setUp(self) -> None:
        text = source_tree.checkout_file("Dockerfile").read_text()
        self.tools = text.split(" AS tools\n", 1)[1].split("\nFROM ", 1)[0]
        self.host = text.split(" AS host\n", 1)[1].split("\nFROM ", 1)[0]

    def test_every_download_is_checked_by_sha256(self) -> None:
        downloads = re.findall(
            r"(?m)^ADD (?:--checksum=sha256:[0-9a-f]{64} \\\n\s+)?(\S+)", self.tools + self.host
        )
        checked = re.findall(
            r"(?m)^ADD --checksum=sha256:[0-9a-f]{64} \\\n\s+(https://\S+)", self.tools + self.host
        )
        self.assertEqual(len(downloads), 3)
        self.assertEqual(downloads, checked)
        self.assertNotIn("curl", self.tools + self.host)

    def test_the_tools_are_their_current_upstream_releases(self) -> None:
        # Trixie's perftest 25.01.0 and iperf3 3.18 are behind; t41's version notes record why.
        self.assertIn("esnet/iperf/releases/download/3.22.1/iperf-3.22.1.tar.gz", self.tools)
        self.assertIn("linux-rdma/perftest/releases/download/26.07.8/", self.tools)
        self.assertIn("ARG DOCKER_CLI=5:29.10.1-1~debian.13~trixie", self.host)
        self.assertIn("ARG COMPOSE=5.8.1-1~debian.13~trixie", self.host)
        self.assertIn('"docker-ce-cli=${DOCKER_CLI}"', self.host)
        self.assertIn('"docker-compose-plugin=${COMPOSE}"', self.host)

    def test_the_rdma_userspace_includes_its_providers(self) -> None:
        # --no-install-recommends leaves out ibverbs-providers, which holds the mlx5 provider.
        for package in ("ibverbs-providers", "libibverbs1", "librdmacm1t64", "iproute2", "procps"):
            self.assertIn(package, self.host)

    def test_the_host_image_installs_no_gateway_extra(self) -> None:
        self.assertIn('-c /tmp/constraints-dev.txt "${wheel}" \\\n', self.host)
        self.assertNotIn("[gateway]", self.host)


class BuildContextTests(unittest.TestCase):
    def test_dockerignore_keeps_out_what_gitignore_keeps_private(self) -> None:
        def rules(path: str) -> set[str]:
            return {
                line.rstrip("/")
                for line in source_tree.checkout_file(path).read_text().splitlines()
                if line and not line.startswith("#")
            }

        docker = rules(".dockerignore")
        private = {rule for rule in rules(".gitignore") if rule.lstrip("!").startswith("config/")}
        private |= {".claude", "local", "runs", "profiles", ".env", ".env.*"}
        self.assertEqual(private - docker, set())


def copy_tracked(destination: Path) -> None:
    """Copy the working tree's tracked files, keeping symlinks, to `destination`."""
    for name in tracked():
        source = ROOT / name
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            target.symlink_to(os.readlink(source))
        elif source.is_file():
            shutil.copy2(source, target)


class DistributionTests(unittest.TestCase):
    # Untracked files an operator could leave in a checkout, in each directory a build reads.
    PLANTED = (
        "deploy/helm/narwhal/values.prod.yaml",
        "deploy/helm/narwhal/templates/values.local.yaml",
        "config/helm/prod.yaml",
        "src/narwhal/dev/private.json",
        "src/narwhal/observability/stack/values.yml",
        "tools/maintenance/hosts.json",
    )

    @classmethod
    def setUpClass(cls) -> None:
        cls.scratch = tempfile.TemporaryDirectory()
        source = Path(cls.scratch.name) / "source"
        dist = Path(cls.scratch.name) / "dist"
        copy_tracked(source)
        for name in cls.PLANTED:
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            (source / name).write_text("private: planted\n")
        build = [sys.executable, "-m", "build", "--no-isolation", "--sdist", "--wheel", "--outdir"]
        subprocess.run([*build, str(dist), str(source)], check=True, capture_output=True)
        wheel = next(dist.glob("*.whl"))
        sdist = next(dist.glob("*.tar.gz"))
        cls.wheel = set(zipfile.ZipFile(wheel).namelist())
        with tarfile.open(sdist) as archive:
            cls.sdist = {
                member.name.split("/", 1)[1] for member in archive.getmembers() if member.isfile()
            }

    @classmethod
    def tearDownClass(cls) -> None:
        cls.scratch.cleanup()

    def test_planted_untracked_files_reach_neither_distribution(self) -> None:
        for name in self.PLANTED:
            self.assertNotIn(name, self.sdist)
            self.assertNotIn(name.removeprefix("src/"), self.wheel)

    def test_wheel_ships_the_tracked_package_files(self) -> None:
        package = {
            name.removeprefix("src/")
            for name in tracked()
            if name.startswith("src/narwhal/") and not name.endswith("README.md")
        }
        shipped = {name for name in self.wheel if not name.split("/")[0].endswith(".dist-info")}
        self.assertEqual(shipped, package)

    @unittest.skipIf(source_tree.SDIST, "compares the sdist with the files the repository tracks")
    def test_sdist_holds_tracked_files_and_every_deploy_and_test_file(self) -> None:
        files = set(tracked())
        generated = {name for name in self.sdist if ".egg-info/" in name}
        self.assertEqual(self.sdist - files - generated, {"PKG-INFO", "setup.cfg"})
        # The sdist's tests run from it, so it holds every file they read under tests/.
        shipped = {name for name in files if name.startswith(("deploy/", "tests/"))}
        self.assertEqual(shipped - self.sdist, set())


class PublicationTests(unittest.TestCase):
    def check(self, files: dict[str, bool]) -> subprocess.CompletedProcess[str]:
        """Run the publication check on a repository that stages `files`, forced when True."""
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
            subprocess.run(["git", "init", "-q", directory], check=True, env=env)
            shutil.copy(ROOT / ".gitignore", repository / ".gitignore")
            for name, forced in {".gitignore": False, **files}.items():
                path = repository / name
                path.parent.mkdir(parents=True, exist_ok=True)
                if not path.exists():
                    path.write_text("{}\n")
                add = ["git", "add", "--force", name] if forced else ["git", "add", name]
                subprocess.run(add, cwd=repository, check=True, env=env)
            return subprocess.run(
                [sys.executable, str(PUBLICATION)],
                cwd=repository,
                capture_output=True,
                text=True,
                env=env,
            )

    def test_force_added_ignored_files_fail_the_check(self) -> None:
        result = self.check(
            {
                "config/hosts.example.json": False,
                "config/helm/prod.yaml": True,
                "local/notes/hosts.md": True,
            }
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("'config/helm/prod.yaml': path .gitignore ignores", result.stderr)
        self.assertIn("'local/notes/hosts.md': path .gitignore ignores", result.stderr)
        self.assertNotIn("hosts.example.json", result.stderr)

    def test_gitignore_exceptions_pass_the_check(self) -> None:
        result = self.check(
            {"config/hosts.example.json": False, "config/fleet.example.yaml": False}
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
