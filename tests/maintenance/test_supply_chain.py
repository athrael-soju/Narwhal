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
import unittest.mock
import zipfile
from importlib import metadata
from pathlib import Path

import yaml
from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from narwhal.observability.stack.start import services
from tests import source_tree
from tools.maintenance import (
    chart_e2e,
    hash_constraints,
    install_pinned,
    refresh_digests,
    release_dry_run,
)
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
    """Return each pin whose marker holds for this interpreter."""
    pins = {}
    for pin in install_pinned.parse((ROOT / "constraints-dev.txt").read_text()):
        if pin.marker is None or Marker(pin.marker).evaluate():
            pins[canonicalize_name(pin.name)] = pin.version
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
        self.assertTrue(self.text.rstrip().endswith('CMD ["narwhal-serve", "--help"]'))

    def test_every_install_takes_only_the_hashed_pins(self) -> None:
        self.assertNotIn("pip install", self.text)
        installs = re.findall(r"python (\S*install_pinned\.py) ([^\n\\&]+)", self.text)
        self.assertEqual(len(installs), 3)
        self.assertEqual(
            installs[0], ("tools/maintenance/install_pinned.py", "--no-cache build setuptools ")
        )
        for script, arguments in installs[1:]:
            self.assertEqual(script, "/tmp/install_pinned.py")
            self.assertIn("--no-cache --constraints /tmp/constraints-dev.txt", arguments)
        self.assertEqual(self.text.count("/src/tools/maintenance/install_pinned.py /tmp/"), 2)
        self.assertIn("python -m build --wheel --no-isolation", self.text)
        pins = constraint_pins()
        for package in ("build", "setuptools"):
            self.assertIn(package, pins)

    def test_the_image_installs_the_gateway_extra(self) -> None:
        self.assertIn('"${wheel}[gateway]"', self.text)

    def test_both_images_run_as_uid_10001(self) -> None:
        self.assertIn("useradd --system --uid 10001 --gid 10001", self.text)
        users = re.findall(r"(?m)^USER (\S+)", self.text)
        self.assertEqual(users, ["10001:10001", "10001:10001"])
        self.assertLess(
            self.text.rindex("install_pinned.py --no-cache"), self.text.rindex("USER 10001")
        )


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
        self.assertIn('--constraints /tmp/constraints-dev.txt "${wheel}" \\\n', self.host)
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


WORKFLOWS = ROOT / ".github" / "workflows"
CONSTRAINTS = (ROOT / "constraints-dev.txt").read_text()
HEX = "0123456789abcdef"


def fake_hash(seed: str) -> str:
    return "".join(HEX[(ord(char) + index) % 16] for index, char in enumerate(seed * 64))[:64]


def unhashed(text: str) -> list[str]:
    return [pin.requirement() for pin in install_pinned.parse(text) if not pin.hashes]


class HashedConstraintTests(unittest.TestCase):
    def test_every_constraint_carries_the_hashes_of_its_files(self) -> None:
        pins = install_pinned.parse(CONSTRAINTS)
        self.assertGreater(len(pins), 100)
        self.assertEqual(unhashed(CONSTRAINTS), [])
        for pin in pins:
            self.assertEqual(len(set(pin.hashes)), len(pin.hashes), pin.name)
        keys = [pin.key for pin in pins]
        self.assertEqual(len(keys), len(set(keys)))

    def test_the_check_names_a_constraint_without_a_hash(self) -> None:
        text = CONSTRAINTS + "six==1.17.0\n"
        self.assertEqual(unhashed(text), ["six==1.17.0"])

    def test_the_file_is_in_the_form_the_tool_writes(self) -> None:
        pins = install_pinned.parse(CONSTRAINTS)
        self.assertEqual(
            install_pinned.render(install_pinned.header(CONSTRAINTS), pins), CONSTRAINTS
        )

    def test_rehash_writes_pypi_hashes_and_keeps_markers(self) -> None:
        text = "# pins\nalpha==1.0 \\\n    --hash=sha256:" + fake_hash("old") + "\n"
        text += 'beta==2.0 ; python_version < "3.12"\n'
        updated, changed = hash_constraints.rehash(
            text, lambda name, version: (fake_hash(name + "b"), fake_hash(name + "a"))
        )
        self.assertEqual(changed, ["alpha==1.0", 'beta==2.0 ; python_version < "3.12"'])
        pins = install_pinned.parse(updated)
        self.assertEqual(pins[1].marker, 'python_version < "3.12"')
        self.assertEqual(pins[0].hashes, tuple(sorted((fake_hash("alphab"), fake_hash("alphaa")))))
        self.assertTrue(updated.startswith("# pins\n"))
        self.assertEqual(
            hash_constraints.rehash(
                updated, lambda n, v: tuple(sorted((fake_hash(n + "b"), fake_hash(n + "a"))))
            )[1],
            [],
        )

    def test_each_supported_python_takes_exactly_one_pymdown_pin(self) -> None:
        markers = [
            Marker(pin.marker or "python_version >= '0'")
            for pin in install_pinned.parse(CONSTRAINTS)
            if pin.name == "pymdown-extensions"
        ]
        self.assertEqual(len(markers), 2)
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
        lowest = int(re.fullmatch(r">=3\.(\d+)", project["requires-python"])[1])  # type: ignore[index]
        highest = max(
            int(found)
            for found in re.findall(r"Python :: 3\.(\d+)$", "\n".join(project["classifiers"]), re.M)
        )
        for minor in range(lowest, highest + 1):
            environment = {"python_version": f"3.{minor}", "python_full_version": f"3.{minor}.0"}
            taken = [marker for marker in markers if marker.evaluate(environment)]
            self.assertEqual(len(taken), 1, f"Python 3.{minor} takes {len(taken)} pins")


class InstallPinnedTests(unittest.TestCase):
    def test_project_requirements_expand_the_projects_own_extras(self) -> None:
        requirements = install_pinned.project_requirements(ROOT, ["dev"])
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())
        for item in project["build-system"]["requires"]:
            self.assertIn(item, requirements)
        for item in project["project"]["optional-dependencies"]["gateway"]:
            self.assertIn(item, requirements)
        self.assertFalse([item for item in requirements if item.startswith("narwhal-inference")])
        with self.assertRaises(SystemExit):
            install_pinned.project_requirements(ROOT, ["missing"])

    def report(self, installs: list[tuple[str, str, str]]) -> object:
        def run(command: list[str], check: bool) -> subprocess.CompletedProcess[str]:
            path = Path(command[command.index("--report") + 1])
            path.write_text(
                json.dumps(
                    {
                        "install": [
                            {
                                "download_info": {"url": url},
                                "metadata": {"name": name, "version": version},
                            }
                            for name, version, url in installs
                        ]
                    }
                )
            )
            return subprocess.CompletedProcess(command, 0)

        return run

    def test_resolve_refuses_a_package_the_constraints_do_not_pin(self) -> None:
        pins = install_pinned.parse("alpha==1.0 \\\n    --hash=sha256:" + fake_hash("a") + "\n")
        installs = [
            ("Alpha", "1.0", "https://files/alpha.whl"),
            ("narwhal-inference", "0.1.0", "file:///src/narwhal.whl"),
            ("beta", "2.0", "https://files/beta.whl"),
        ]
        with (
            unittest.mock.patch.object(subprocess, "run", self.report(installs)),
            self.assertRaisesRegex(SystemExit, "does not pin beta==2.0"),
        ):
            install_pinned.resolve(PIP, ROOT / "c.txt", pins, ["x"])
        with unittest.mock.patch.object(subprocess, "run", self.report(installs[:2])):
            resolved = install_pinned.resolve(PIP, ROOT / "c.txt", pins, ["x"])
        self.assertEqual([pin.name for pin in resolved], ["alpha"])

    def test_resolve_refuses_another_version_of_a_pinned_package(self) -> None:
        pins = install_pinned.parse("alpha==1.0 \\\n    --hash=sha256:" + fake_hash("a") + "\n")
        installs = [("alpha", "1.1", "https://files/alpha.whl")]
        with (
            unittest.mock.patch.object(subprocess, "run", self.report(installs)),
            self.assertRaisesRegex(SystemExit, "does not pin alpha==1.1"),
        ):
            install_pinned.resolve(PIP, ROOT / "c.txt", pins, ["x"])

    def test_install_takes_hashed_pins_then_the_project_without_dependencies(self) -> None:
        commands: list[list[str]] = []
        hashed: list[str] = []
        report = self.report([("pyyaml", constraint_pins()["pyyaml"], "https://files/pyyaml.whl")])

        def run(command: list[str], check: bool) -> subprocess.CompletedProcess[str]:
            commands.append(command)
            if "--dry-run" in command:
                return report(command, check)  # type: ignore[operator]
            if "-r" in command:
                hashed.append(Path(command[command.index("-r") + 1]).read_text())
            return subprocess.CompletedProcess(command, 0)

        with unittest.mock.patch.object(subprocess, "run", run):
            install_pinned.main(
                [
                    "--project",
                    ".",
                    "--extras",
                    "dev",
                    "--editable",
                    "--python",
                    "py",
                    "--installer",
                    "pip",
                ]
            )
        self.assertIn("--dry-run", commands[0])
        self.assertIn("--only-binary=:all:", commands[0])
        self.assertNotIn("--hash", Path(commands[0][commands[0].index("-c") + 1]).name)
        self.assertEqual(
            commands[1][:8],
            [
                "py",
                "-m",
                "pip",
                "install",
                "--only-binary=:all:",
                "--require-hashes",
                "--no-deps",
                "-r",
            ],
        )
        self.assertEqual(
            commands[2],
            ["py", "-m", "pip", "install", "--no-deps", "--no-build-isolation", "-e", "."],
        )
        self.assertEqual(commands[3], ["py", "-m", "pip", "check"])
        self.assertEqual(len(commands), 4)
        [requirements] = hashed
        self.assertRegex(requirements, r"^pyyaml==\S+ \\\n    --hash=sha256:[0-9a-f]{64}")

    def test_a_wheel_install_installs_the_file_without_its_extras(self) -> None:
        commands: list[list[str]] = []
        report = self.report([])
        with tempfile.TemporaryDirectory() as directory:
            wheel = Path(directory) / "narwhal_inference-0.1.0-py3-none-any.whl"
            wheel.write_bytes(b"")

            def run(command: list[str], check: bool) -> subprocess.CompletedProcess[str]:
                commands.append(command)
                return (
                    report(command, check)
                    if "--dry-run" in command
                    else subprocess.CompletedProcess(command, 0)
                )  # type: ignore[operator]

            with unittest.mock.patch.object(subprocess, "run", run):
                install_pinned.main(
                    [
                        f"{wheel}[gateway]",
                        "build",
                        "--python",
                        "py",
                        "--no-cache",
                        "--installer",
                        "pip",
                    ]
                )
        self.assertEqual(commands[0][-2:], [f"{wheel}[gateway]", "build"])
        self.assertIn("--no-cache-dir", commands[1])
        self.assertEqual(commands[2][-1], str(wheel))
        self.assertNotIn("build", commands[2][4:])

    def compiled(self, lines: list[str], commands: list[list[str]]) -> object:
        def run(command: list[str], check: bool) -> subprocess.CompletedProcess[str]:
            commands.append(command)
            if command[:3] == ["uv", "pip", "compile"]:
                Path(command[command.index("-o") + 1]).write_text("\n".join(lines) + "\n")
            return subprocess.CompletedProcess(command, 0)

        return run

    def test_an_interpreter_without_pip_installs_the_same_steps_with_uv(self) -> None:
        def probe(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, 1)

        with (
            unittest.mock.patch.object(subprocess, "run", probe),
            unittest.mock.patch.object(install_pinned.shutil, "which", return_value="/bin/uv"),
        ):
            self.assertTrue(install_pinned.installer("py", "auto", False).uv)
        with (
            unittest.mock.patch.object(subprocess, "run", probe),
            unittest.mock.patch.object(install_pinned.shutil, "which", return_value=None),
            self.assertRaisesRegex(SystemExit, "has no pip and uv is not on PATH"),
        ):
            install_pinned.installer("py", "auto", False)
        commands: list[list[str]] = []
        version = constraint_pins()["pyyaml"]
        lines = [f"pyyaml=={version}", "narwhal-inference @ file:///src"]
        with unittest.mock.patch.object(subprocess, "run", self.compiled(lines, commands)):
            install_pinned.main(
                [
                    "--project",
                    ".",
                    "--extras",
                    "dev",
                    "--editable",
                    "--python",
                    "py",
                    "--installer",
                    "uv",
                ]
            )
        self.assertEqual(commands[0][:5], ["uv", "pip", "compile", commands[0][3], "--python"])
        self.assertIn("--only-binary=:all:", commands[0])
        self.assertEqual(
            commands[1][:9],
            [
                "uv",
                "pip",
                "install",
                "--python",
                "py",
                "--only-binary=:all:",
                "--require-hashes",
                "--no-deps",
                "-r",
            ],
        )
        self.assertEqual(
            commands[2],
            [
                "uv",
                "pip",
                "install",
                "--python",
                "py",
                "--no-deps",
                "--no-build-isolation",
                "-e",
                ".",
            ],
        )
        self.assertEqual(commands[3], ["uv", "pip", "check", "--python", "py"])

    def test_the_uv_path_refuses_a_package_the_constraints_do_not_pin(self) -> None:
        pins = install_pinned.parse("alpha==1.0 \\\n    --hash=sha256:" + fake_hash("a") + "\n")
        commands: list[list[str]] = []
        lines = ["alpha==1.0", "annotated-doc==0.0.5"]
        with (
            unittest.mock.patch.object(subprocess, "run", self.compiled(lines, commands)),
            self.assertRaisesRegex(SystemExit, "does not pin annotated-doc==0.0.5"),
        ):
            install_pinned.resolve(
                install_pinned.Installer("py", uv=True), ROOT / "c.txt", pins, ["x"]
            )


PIP = install_pinned.Installer("python", uv=False)


class InstallCommandTests(unittest.TestCase):
    INSTALL = re.compile(r"(?:pip|pip3) install\b[^\n]*")

    def test_no_workflow_installs_against_the_constraints_with_pip(self) -> None:
        for path in sorted(WORKFLOWS.glob("*.yml")):
            text = path.read_text()
            with self.subTest(workflow=path.name):
                self.assertNotIn("-c constraints-dev.txt", text)
                for install in self.INSTALL.findall(text):
                    self.assertRegex(install, r"pip install dist/\*\.whl$", install)

    def test_every_workflow_build_uses_the_installed_build_dependencies(self) -> None:
        builds = []
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for build in re.findall(r"python -m build\b[^\n]*", path.read_text()):
                builds.append(build)
                with self.subTest(workflow=path.name, build=build):
                    self.assertIn("--no-isolation", build.split())
        self.assertEqual(len(builds), 2)

    def test_each_smoke_install_says_it_installs_unpinned(self) -> None:
        for name in ("ci.yml", "release.yml"):
            text = (WORKFLOWS / name).read_text()
            self.assertIn(
                "# Installs as a user does, unpinned, so the check sees what PyPI's resolver picks."
                "\n          python -m pip install dist/*.whl\n",
                text,
                name,
            )

    def test_each_workflow_install_of_the_checkout_uses_the_hashed_pins(self) -> None:
        expected = {
            "ci.yml": [
                "python tools/maintenance/install_pinned.py --project . --extras dev --editable",
                "python tools/maintenance/install_pinned.py --project . --extras dev --editable",
                "python tools/maintenance/install_pinned.py build twine setuptools",
                "python tools/maintenance/install_pinned.py --project . --extras dev,docs",
            ],
            "docs.yml": ["python tools/maintenance/install_pinned.py --project . --extras docs"],
            "release.yml": [
                "python tools/maintenance/install_pinned.py --project . --extras dev --editable",
                "python tools/maintenance/install_pinned.py --project .",
                "python tools/maintenance/install_pinned.py --project .",
                "python tools/maintenance/install_pinned.py "
                '--python "$RUNNER_TEMP/installed/bin/python" dist/*.whl',
            ],
        }
        for name, installs in expected.items():
            found = re.findall(
                r"python tools/maintenance/install_pinned\.py[^\n]*", (WORKFLOWS / name).read_text()
            )
            self.assertEqual(found, installs, name)


PINNED_SCHEMAS = re.compile(
    r"^https://raw\.githubusercontent\.com/yannh/kubernetes-json-schema/[0-9a-f]{40}/"
)
LOCAL_SCHEMAS = "{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"


def chart_check(makefile: str) -> str:
    return makefile.split("\nchart-check:", 1)[1].split("\n\n", 1)[0]


def unpinned_schema_locations(makefile: str) -> list[str]:
    """Return each chart-check schema location that is neither a pinned commit nor the checkout."""
    variables = dict(re.findall(r"(?m)^([A-Z_]+) :?= (.+)$", makefile))
    unpinned = []
    for location in re.findall(r"-schema-location '?([^'\s]+)'?", chart_check(makefile)):
        value = re.sub(r"\$\(([A-Z_]+)\)", lambda found: variables[found[1]], location)
        local = value == f"{variables['CHART_SCHEMAS']}/{LOCAL_SCHEMAS}"
        if not local and not PINNED_SCHEMAS.match(value):
            unpinned.append(value)
    return unpinned


class SchemaPinTests(unittest.TestCase):
    def test_every_kubeconform_schema_location_is_local_or_a_pinned_commit(self) -> None:
        makefile = (ROOT / "Makefile").read_text()
        self.assertEqual(len(re.findall(r"-schema-location ", chart_check(makefile))), 2)
        self.assertEqual(unpinned_schema_locations(makefile), [])

    def test_the_check_refuses_an_unpinned_schema_location(self) -> None:
        makefile = (ROOT / "Makefile").read_text()
        pinned = re.search(r"(?m)^KUBERNETES_SCHEMAS := (\S+)$", makefile)
        assert pinned is not None
        for location in (
            "default",
            "https://raw.githubusercontent.com/yannh/kubernetes-json-schema/master/x.json",
            "https://example.com/schemas/{{.ResourceKind}}.json",
        ):
            with self.subTest(location=location):
                doctored = makefile.replace(pinned[0], f"KUBERNETES_SCHEMAS := {location}")
                self.assertEqual(unpinned_schema_locations(doctored), [location])

    def test_every_downloaded_crd_bundle_has_a_sha256(self) -> None:
        from tools.maintenance import gateway_crds, operator_schemas

        self.assertRegex(operator_schemas.SHA256, r"^[0-9a-f]{64}$")
        self.assertTrue(operator_schemas.URL.startswith("https://"))
        self.assertTrue(gateway_crds.BUNDLES)
        for url, digest in gateway_crds.BUNDLES.values():
            self.assertTrue(url.startswith("https://"), url)
            self.assertRegex(digest, r"^[0-9a-f]{64}$", url)


class RefreshDigestTests(unittest.TestCase):
    OLD = "1" * 64
    STAY = "2" * 64
    NEW = "3" * 64

    def repository(self) -> Path:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        files = {
            "values.yaml": f'haproxy: "haproxy:3.4-alpine@sha256:{self.OLD}"\n',
            "pins.py": f'IMAGE = (\n    "haproxy:3.4-alpine"\n    "@sha256:{self.OLD}"\n)\n',
            "e2e.py": f'COPY = "docker.io/library/haproxy@sha256:{self.OLD}"\n',
            "compose.yml": f"image: prom/prometheus:v3.16.0@sha256:{self.STAY}\n",
            "tests/golden.json": f'"haproxy:3.4-alpine@sha256:{self.OLD}"\n',
        }
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        subprocess.run(["git", "init", "-q", str(root)], check=True, env=env)
        subprocess.run(["git", "add", "."], cwd=root, check=True, env=env)
        return root

    def test_a_moved_tag_updates_every_copy_of_its_digest(self) -> None:
        root = self.repository()
        resolved = {
            "haproxy:3.4-alpine": f"sha256:{self.NEW}",
            "prom/prometheus:v3.16.0": f"sha256:{self.STAY}",
        }
        outcome = refresh_digests.refresh(root, resolved.__getitem__)
        self.assertEqual(
            outcome.moved, {"haproxy:3.4-alpine": (f"sha256:{self.OLD}", f"sha256:{self.NEW}")}
        )
        self.assertEqual(outcome.files, {"values.yaml", "pins.py", "e2e.py"})
        for name in ("values.yaml", "pins.py", "e2e.py"):
            self.assertIn(self.NEW, (root / name).read_text(), name)
            self.assertNotIn(self.OLD, (root / name).read_text(), name)
        self.assertIn(self.STAY, (root / "compose.yml").read_text())
        self.assertIn(self.OLD, (root / "tests/golden.json").read_text())
        self.assertEqual(outcome.digest_only, {"docker.io/library/haproxy"})
        self.assertIn("- [x] Run CI", refresh_digests.summary(outcome))

    def test_a_registry_failure_leaves_the_pin_and_is_reported(self) -> None:
        root = self.repository()

        def resolve(reference: str) -> str:
            if reference.startswith("haproxy"):
                raise subprocess.CalledProcessError(1, ["docker"], stderr="denied")
            return f"sha256:{self.STAY}"

        outcome = refresh_digests.refresh(root, resolve)
        self.assertEqual(outcome.moved, {})
        self.assertIn("haproxy:3.4-alpine", outcome.failed)
        self.assertIn(self.OLD, (root / "values.yaml").read_text())
        self.assertIn("haproxy:3.4-alpine", refresh_digests.summary(outcome))

    def test_a_registry_answer_that_is_not_a_digest_leaves_the_pin(self) -> None:
        for answer in ("latest", "sha256:abc", f"sha512:{self.NEW}", f"sha256:{self.NEW}\n"):
            with self.subTest(answer=answer):
                root = self.repository()
                outcome = refresh_digests.refresh(root, lambda reference, answer=answer: answer)
                self.assertEqual(outcome.moved, {})
                self.assertIn("haproxy:3.4-alpine", outcome.failed)
                self.assertIn("not a sha256 digest", outcome.failed["haproxy:3.4-alpine"])
                self.assertIn(self.OLD, (root / "values.yaml").read_text())

    def test_a_digest_only_copy_moves_with_its_tag_pin(self) -> None:
        root = self.repository()
        resolved = {
            "haproxy:3.4-alpine": f"sha256:{self.NEW}",
            "prom/prometheus:v3.16.0": f"sha256:{self.STAY}",
        }
        refresh_digests.refresh(root, resolved.__getitem__)
        self.assertEqual(
            (root / "e2e.py").read_text(), f'COPY = "docker.io/library/haproxy@sha256:{self.NEW}"\n'
        )

    def test_the_repository_pins_are_found(self) -> None:
        found = {
            reference
            for name in refresh_digests.tracked(ROOT)
            if (text := refresh_digests.read(ROOT / name)) is not None
            for reference, _ in refresh_digests.pins(text)
        }
        for image in (
            services.PROMETHEUS_IMAGE,
            services.GRAFANA_IMAGE,
            services.RENDERER_IMAGE,
            chart_e2e.NODE_IMAGE,
            release_dry_run.REGISTRY_IMAGE,
        ):
            self.assertIn(image.split("@")[0], found)
        source_tree.checkout_file("Dockerfile")
        self.assertIn("python:3.15-slim-trixie", found)


class AutomationTests(unittest.TestCase):
    def test_dependabot_updates_actions_and_python_pins_with_allowed_titles(self) -> None:
        config = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text())
        updates = {update["package-ecosystem"]: update for update in config["updates"]}
        self.assertEqual(set(updates), {"github-actions", "pip"})
        allowed = re.search(r"types: \|\n((?:\s+\w+\n)+)", (WORKFLOWS / "pr-title.yml").read_text())
        assert allowed is not None
        types = set(allowed[1].split())
        for update in updates.values():
            self.assertEqual(update["directory"], "/")
            self.assertIn(update["commit-message"]["prefix"], types)
            [group] = update["groups"].values()
            self.assertEqual(group["patterns"], ["*"])
        self.assertEqual(updates["pip"]["ignore"], [{"dependency-name": "pymdown-extensions"}])

    def test_ci_runs_on_a_dependabot_pull_request_without_the_box(self) -> None:
        text = (WORKFLOWS / "ci.yml").read_text()
        gate = (
            "(github.event.pull_request.user.login == 'dependabot[bot]'"
            " && github.event.action != 'edited')"
        )
        self.assertEqual(
            text.count(gate), text.count("contains(github.event.pull_request.body, '- [x] Run CI')")
        )
        self.assertEqual(text.count(gate), 6)

    def test_the_digest_workflow_refreshes_weekly_and_dispatches_ci(self) -> None:
        workflow = yaml.safe_load((WORKFLOWS / "digests.yml").read_text())
        triggers = workflow.get("on", workflow.get(True))
        self.assertEqual(set(triggers), {"schedule", "workflow_dispatch"})
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        job = workflow["jobs"]["refresh"]
        self.assertEqual(
            job["permissions"], {"contents": "write", "pull-requests": "write", "actions": "write"}
        )
        self.assertEqual(job["steps"][0]["with"]["ref"], "main")
        script = "\n".join(step.get("run", "") for step in job["steps"])
        self.assertIn(
            'python tools/maintenance/refresh_digests.py --summary "$RUNNER_TEMP/summary.md"',
            script,
        )
        self.assertIn('gh workflow run ci.yml --repo "$GITHUB_REPOSITORY" --ref "$BRANCH"', script)
        self.assertIn("--base main", script)
        self.assertIn(job["env"]["TITLE"].split(":")[0].split("(")[0], {"build"})


def copy_tracked(destination: Path) -> None:
    for name in tracked():
        source = ROOT / name
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            target.symlink_to(os.readlink(source))
        elif source.is_file():
            shutil.copy2(source, target)


class DistributionTests(unittest.TestCase):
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
        shipped = {name for name in files if name.startswith(("deploy/", "tests/"))}
        self.assertEqual(shipped - self.sdist, set())


class PublicationTests(unittest.TestCase):
    def check(self, files: dict[str, bool]) -> subprocess.CompletedProcess[str]:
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
