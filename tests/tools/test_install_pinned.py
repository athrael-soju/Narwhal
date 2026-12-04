"""Tests for the hashed pins of constraints-dev.txt and the installs that take only those pins."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from tools.maintenance import hash_constraints, install_pinned

ROOT = Path(__file__).resolve().parents[2]
CONSTRAINTS = (ROOT / "constraints-dev.txt").read_text()
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())
HEX = "0123456789abcdef"


def fake_hash(seed: str) -> str:
    """SHA-256-shaped hex string derived from a seed."""
    return "".join(HEX[(ord(char) + index) % 16] for index, char in enumerate(seed * 64))[:64]


def unhashed(text: str) -> list[str]:
    """Requirements of the pins in a constraints text that carry no hash."""
    return [pin.requirement() for pin in install_pinned.parse(text) if not pin.hashes]


def constraint_pins() -> dict[str, str]:
    """Version of each pin whose marker matches this interpreter."""
    return {
        canonicalize_name(pin.name): pin.version
        for pin in install_pinned.parse(CONSTRAINTS)
        if pin.marker is None or Marker(pin.marker).evaluate()
    }


ALPHA = install_pinned.parse(f"alpha==1.0 \\\n    --hash=sha256:{fake_hash('a')}\n")


class Runner:
    """Fake `subprocess.run` that records each command and responds to each resolution."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.hashed: list[str] = []
        self.constraints: list[str] = []
        self.resolved: list[tuple[str, str, str]] = []
        self.has_pip = True

    def __call__(self, command: list[str], **options: object) -> subprocess.CompletedProcess:
        """Record the command and write the files that a resolution writes."""
        self.commands.append(command)
        if "-c" in command:
            self.constraints.append(Path(command[command.index("-c") + 1]).read_text())
        if command[1:] == ["-m", "pip", "--version"]:
            return subprocess.CompletedProcess(command, 0 if self.has_pip else 1)
        if "--dry-run" in command:
            installs = [
                {"download_info": {"url": url}, "metadata": {"name": name, "version": version}}
                for name, version, url in self.resolved
            ]
            report = Path(command[command.index("--report") + 1])
            report.write_text(json.dumps({"install": installs}))
        elif command[:3] == ["uv", "pip", "compile"]:
            lines = [
                f"{name} @ {url}" if url.startswith("file:") else f"{name}=={version}"
                for name, version, url in self.resolved
            ]
            Path(command[command.index("-o") + 1]).write_text("".join(f"{x}\n" for x in lines))
        elif "-r" in command:
            self.hashed.append(Path(command[command.index("-r") + 1]).read_text())
        return subprocess.CompletedProcess(command, 0)


@pytest.fixture
def runner(monkeypatch) -> Runner:
    """Fake `subprocess.run` installed for the installer."""
    fake = Runner()
    monkeypatch.setattr(subprocess, "run", fake)
    return fake


def test_every_constraint_carries_the_hashes_of_its_files():
    pins = install_pinned.parse(CONSTRAINTS)

    assert unhashed(CONSTRAINTS) == []
    for pin in pins:
        assert len(set(pin.hashes)) == len(pin.hashes), pin.name
    keys = [pin.key for pin in pins]
    assert len(keys) == len(set(keys))


def test_every_direct_requirement_has_a_pin():
    pinned = {canonicalize_name(pin.name) for pin in install_pinned.parse(CONSTRAINTS)}
    extras = list(PROJECT["project"]["optional-dependencies"])

    for item in install_pinned.project_requirements(ROOT, extras):
        assert canonicalize_name(Requirement(item).name) in pinned, item


def test_the_hash_check_names_a_constraint_without_a_hash():
    assert unhashed(CONSTRAINTS + "six==1.17.0\n") == ["six==1.17.0"]


def test_the_constraints_are_in_the_form_the_tool_writes():
    pins = install_pinned.parse(CONSTRAINTS)

    assert install_pinned.render(install_pinned.header(CONSTRAINTS), pins) == CONSTRAINTS


def test_rehash_writes_pypi_hashes_and_keeps_markers():
    text = f"# pins\nalpha==1.0 \\\n    --hash=sha256:{fake_hash('old')}\n"
    text += 'beta==2.0 ; python_version < "3.12"\n'

    def hashes(name: str, version: str) -> tuple[str, ...]:
        return fake_hash(name + "b"), fake_hash(name + "a")

    updated, changed = hash_constraints.rehash(text, hashes)

    assert changed == ["alpha==1.0", 'beta==2.0 ; python_version < "3.12"']
    pins = install_pinned.parse(updated)
    assert pins[1].marker == 'python_version < "3.12"'
    assert pins[0].hashes == tuple(sorted((fake_hash("alphab"), fake_hash("alphaa"))))
    assert updated.startswith("# pins\n")
    assert hash_constraints.rehash(updated, hashes)[1] == []


def test_each_supported_python_takes_exactly_one_pymdown_pin():
    markers = [
        Marker(pin.marker or "python_version >= '0'")
        for pin in install_pinned.parse(CONSTRAINTS)
        if pin.name == "pymdown-extensions"
    ]
    lowest = re.fullmatch(r">=3\.(\d+)", PROJECT["project"]["requires-python"])
    assert lowest is not None
    classifiers = "\n".join(PROJECT["project"]["classifiers"])
    highest = max(int(minor) for minor in re.findall(r"Python :: 3\.(\d+)$", classifiers, re.M))

    assert len(markers) == 2
    for minor in range(int(lowest[1]), highest + 1):
        environment = {"python_version": f"3.{minor}", "python_full_version": f"3.{minor}.0"}
        taken = [marker for marker in markers if marker.evaluate(environment)]
        assert len(taken) == 1, f"Python 3.{minor} takes {len(taken)} pins"


def test_project_requirements_expand_the_projects_own_extras():
    requirements = install_pinned.project_requirements(ROOT, ["dev"])

    for item in PROJECT["build-system"]["requires"]:
        assert item in requirements
    for item in PROJECT["project"]["optional-dependencies"]["gateway"]:
        assert item in requirements
    assert not [item for item in requirements if item.startswith("narwhal-inference")]


def test_project_requirements_refuse_an_extra_the_project_lacks():
    with pytest.raises(SystemExit, match="has no extra 'missing'"):
        install_pinned.project_requirements(ROOT, ["missing"])


def test_resolve_takes_the_pins_of_the_index_packages_only(runner):
    runner.resolved = [
        ("Alpha", "1.0", "https://files/alpha.whl"),
        ("narwhal-inference", "0.1.0", "file:///src/narwhal.whl"),
    ]

    resolved = install_pinned.resolve(PIP, ROOT / "c.txt", ALPHA, ["x"])

    assert [pin.name for pin in resolved] == ["alpha"]


@pytest.mark.parametrize("uv", [False, True], ids=["pip", "uv"])
@pytest.mark.parametrize(
    ("resolved", "missing"),
    [
        ([("alpha", "1.0", "https://a"), ("beta", "2.0", "https://b")], "beta==2.0"),
        ([("alpha", "1.1", "https://a")], "alpha==1.1"),
    ],
    ids=["unpinned-package", "other-version"],
)
def test_resolve_refuses_a_package_the_constraints_do_not_pin(runner, uv, resolved, missing):
    runner.resolved = resolved

    with pytest.raises(SystemExit, match=f"does not pin {missing}"):
        install_pinned.resolve(install_pinned.Installer("py", uv=uv), ROOT / "c.txt", ALPHA, ["x"])


PIP = install_pinned.Installer("python", uv=False)


def test_install_takes_hashed_pins_then_the_project_without_dependencies(runner):
    runner.resolved = [("pyyaml", constraint_pins()["pyyaml"], "https://files/pyyaml.whl")]

    install_pinned.main(
        ["--project", ".", "--extras", "dev", "--editable", "--python", "py", "--installer", "pip"]
    )

    resolution, hashed, project, check = runner.commands
    assert "--dry-run" in resolution
    assert "--only-binary=:all:" in resolution
    [constraints] = runner.constraints
    assert "--hash" not in constraints
    assert "pyyaml==" in constraints
    assert hashed[:8] == [
        "py", "-m", "pip", "install", "--only-binary=:all:", "--require-hashes", "--no-deps", "-r"
    ]  # fmt: skip
    assert project == ["py", "-m", "pip", "install", "--no-deps", "--no-build-isolation", "-e", "."]
    assert check == ["py", "-m", "pip", "check"]
    [requirements] = runner.hashed
    assert re.match(r"pyyaml==\S+ \\\n    --hash=sha256:[0-9a-f]{64}", requirements)


def test_a_wheel_install_installs_the_file_without_its_extras(runner, tmp_path):
    wheel = tmp_path / "narwhal_inference-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"")

    install_pinned.main(
        [f"{wheel}[gateway]", "build", "--python", "py", "--no-cache", "--installer", "pip"]
    )

    resolution, hashed, local, _ = runner.commands
    assert resolution[-2:] == [f"{wheel}[gateway]", "build"]
    assert "--no-cache-dir" in hashed
    assert local[-1] == str(wheel)
    assert "build" not in local[4:]


def test_an_interpreter_without_pip_installs_with_uv(runner, monkeypatch):
    runner.has_pip = False
    monkeypatch.setattr(install_pinned.shutil, "which", lambda name: f"/bin/{name}")

    assert install_pinned.installer("py", "auto", False).uv


def test_an_interpreter_without_pip_or_uv_is_refused(runner, monkeypatch):
    runner.has_pip = False
    monkeypatch.setattr(install_pinned.shutil, "which", lambda name: None)

    with pytest.raises(SystemExit, match="has no pip and uv is not on PATH"):
        install_pinned.installer("py", "auto", False)


def test_the_uv_install_takes_the_same_steps(runner):
    runner.resolved = [
        ("pyyaml", constraint_pins()["pyyaml"], "https://files/pyyaml.whl"),
        ("narwhal-inference", "0.1.0", "file:///src"),
    ]

    install_pinned.main(
        ["--project", ".", "--extras", "dev", "--editable", "--python", "py", "--installer", "uv"]
    )

    resolution, hashed, project, check = runner.commands
    assert resolution[:5] == ["uv", "pip", "compile", resolution[3], "--python"]
    assert "--only-binary=:all:" in resolution
    assert hashed[:9] == [
        "uv", "pip", "install", "--python", "py", "--only-binary=:all:", "--require-hashes",
        "--no-deps", "-r",
    ]  # fmt: skip
    assert project == [
        "uv", "pip", "install", "--python", "py", "--no-deps", "--no-build-isolation", "-e", ".",
    ]  # fmt: skip
    assert check == ["uv", "pip", "check", "--python", "py"]


@pytest.fixture
def dockerfile() -> str:
    """Text of the repository's Dockerfile, which a source distribution does not contain."""
    path = ROOT / "Dockerfile"
    if not path.exists():
        pytest.skip("the Dockerfile is in the repository, not the source distribution")
    return path.read_text()


def test_every_image_install_takes_only_the_hashed_pins(dockerfile):
    installs = re.findall(r"python (\S*install_pinned\.py) ([^\n\\&]+)", dockerfile)

    assert "pip install" not in dockerfile
    assert installs[0] == ("tools/maintenance/install_pinned.py", "--no-cache build setuptools ")
    assert len(installs) == 3
    for script, arguments in installs[1:]:
        assert script == "/tmp/install_pinned.py"
        assert "--no-cache --constraints /tmp/constraints-dev.txt" in arguments
    assert dockerfile.count("/src/tools/maintenance/install_pinned.py /tmp/") == 2
    assert "python -m build --wheel --no-isolation" in dockerfile
    assert {"build", "setuptools"} <= set(constraint_pins())


def test_both_images_install_before_they_drop_to_uid_10001(dockerfile):
    assert re.findall(r"(?m)^USER (\S+)", dockerfile) == ["10001:10001", "10001:10001"]
    assert dockerfile.rindex("install_pinned.py --no-cache") < dockerfile.rindex("USER 10001")


def test_the_host_image_installs_no_gateway_extra(dockerfile):
    host = dockerfile.split(" AS host", 1)[1].split("\nFROM ", 1)[0]

    assert '--constraints /tmp/constraints-dev.txt "${wheel}" \\\n' in host
    assert "[gateway]" not in host


# Each stand-in appends its name and arguments to $LOG. python has pip only when $PIP is set.
STAND_IN = """#!/bin/sh
printf '%s %s\\n' "$(basename "$0")" "$*" >> "$LOG"
if [ "$1 $2 $3" = "-m pip --version" ] && [ -z "$PIP" ]; then exit 1; fi
"""


@pytest.mark.skipif(shutil.which("make") is None, reason="needs make")
@pytest.mark.parametrize("pip", [True, False], ids=["pip", "no-pip"])
@pytest.mark.parametrize(("target", "extra"), [("docs-setup", "docs"), ("sync", "dev")])
def test_every_make_install_runs_the_hashed_installer(tmp_path, pip, target, extra):
    log = tmp_path / "log"
    for name in ("python", "uv"):
        (tmp_path / name).write_text(STAND_IN)
        (tmp_path / name).chmod(0o755)
    env = {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "LOG": str(log)}

    subprocess.run(
        ["make", "--no-print-directory", "-C", str(ROOT), target, f"VENV_PYTHON={tmp_path}/python"],
        env=env | ({"PIP": "1"} if pip else {}),
        check=True,
        capture_output=True,
    )

    # install_pinned.py, not make, picks pip or uv.
    assert log.read_text().splitlines() == [
        f"python tools/maintenance/install_pinned.py --project . --extras {extra} --editable"
    ]
