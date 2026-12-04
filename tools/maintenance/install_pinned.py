"""Install the checkout, a wheel or a tool with only the hashed pins of `constraints-dev.txt`.

`python tools/maintenance/install_pinned.py --project . --extras dev --editable` resolves the
project's build and runtime requirements and the extras against the pins, installs exactly the
resolved packages in pip's hash-checking mode, then installs the project with `--no-deps
--no-build-isolation` and runs `pip check`. A positional wheel, with optional `[extras]`, is
installed the same way, and a positional name such as `build` installs that pin. The script
fails when the resolution needs a package that the constraints do not pin, and takes only wheels
from the index, since building a source archive would fetch unhashed build dependencies. An
interpreter without pip, such as one in a `uv venv`, gets the same steps through `uv pip`.

pip turns hash-checking mode on for an install whose constraints carry a hash, and that mode
refuses the unpinned project itself, so one `pip install -c` cannot install against hashed pins.
The script imports only the standard library: it runs before anything is installed.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

# The image build runs a copy of the script from /tmp, where parents[2] does not exist.
ROOT = Path(__file__).resolve().parent.parent.parent
CONSTRAINTS = ROOT / "constraints-dev.txt"
HASH = re.compile(r"--hash=sha256:([0-9a-f]{64})")
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)\s*(?:;\s*(.+?))?\s*$")
REQUIREMENT_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[([^\]]*)\])?")


@dataclass(frozen=True)
class Pin:
    """One `name==version` line of the constraints, with its marker and file hashes."""

    name: str
    version: str
    marker: str | None
    hashes: tuple[str, ...]

    @property
    def key(self) -> tuple[str, str]:
        """Canonical name and version, the identity of a resolved package."""
        return canonical(self.name), self.version

    def requirement(self) -> str:
        """The `name==version` requirement, with its marker."""
        marker = f" ; {self.marker}" if self.marker else ""
        return f"{self.name}=={self.version}{marker}"


def canonical(name: str) -> str:
    """Project name in its PEP 503 normalized form."""
    return re.sub(r"[-_.]+", "-", name).lower()


def logical_lines(text: str) -> list[str]:
    """Lines of a requirements text, with continuations joined and comments dropped."""
    joined = re.sub(r"\\\n", " ", text)
    lines = []
    for line in joined.splitlines():
        stripped = line.split(" #", 1)[0].strip()
        if stripped and not stripped.startswith("#"):
            lines.append(stripped)
    return lines


def parse(text: str) -> list[Pin]:
    """Pins of constraints in pip-compile's hashed format."""
    pins = []
    for line in logical_lines(text):
        requirement = line.split(" --hash=", 1)[0].strip()
        found = PIN.match(requirement)
        if found is None:
            raise ValueError(f"constraint {requirement!r} is not one name==version pin")
        name, version, marker = found.groups()
        pins.append(Pin(name, version, marker, tuple(HASH.findall(line))))
    return pins


def render(header: Sequence[str], pins: Iterable[Pin]) -> str:
    """Constraints text of pins in pip-compile's hashed format, after the header lines."""
    lines = list(header)
    for pin in pins:
        lines.append(f"{pin.requirement()} \\")
        hashes = [f"    --hash=sha256:{digest}" for digest in pin.hashes]
        lines.extend(f"{line} \\" for line in hashes[:-1])
        lines.append(hashes[-1])
    return "\n".join(lines) + "\n"


def header(text: str) -> list[str]:
    """Comment lines at the top of a constraints text."""
    lines = []
    for line in text.splitlines():
        if not line.startswith("#"):
            break
        lines.append(line)
    return lines


def project_requirements(project: Path, extras: Sequence[str]) -> list[str]:
    """Build, runtime and extra requirements of a project, with its own extras expanded."""
    data = tomllib.loads((project / "pyproject.toml").read_text())
    name = canonical(data["project"]["name"])
    optional = data["project"].get("optional-dependencies", {})
    requirements = [*data["build-system"]["requires"], *data["project"]["dependencies"]]
    pending, seen = list(extras), set()
    while pending:
        extra = pending.pop()
        if extra in seen:
            continue
        if extra not in optional:
            raise SystemExit(f"{project / 'pyproject.toml'} has no extra {extra!r}")
        seen.add(extra)
        for item in optional[extra]:
            found = REQUIREMENT_NAME.match(item)
            if found and canonical(found[1]) == name:
                pending.extend(part.strip() for part in (found[2] or "").split(",") if part)
            else:
                requirements.append(item)
    return requirements


ONLY_WHEELS = "--only-binary=:all:"


@dataclass(frozen=True)
class Installer:
    """The commands of pip, or of uv for an environment without pip, against one interpreter."""

    python: str
    uv: bool
    no_cache: bool = False

    def pip(self, *arguments: str) -> list[str]:
        """Command of a pip subcommand against the interpreter."""
        if self.uv:
            return ["uv", "pip", arguments[0], "--python", self.python, *arguments[1:]]
        return [self.python, "-m", "pip", *arguments]

    def install(self, *arguments: str) -> list[str]:
        """Command of an install against the interpreter."""
        cache = (["--no-cache"] if self.uv else ["--no-cache-dir"]) if self.no_cache else []
        return self.pip("install", *cache, *arguments)

    def resolved(self, plain: Path, targets: Sequence[str], scratch: Path) -> list[tuple[str, str]]:
        """`(name, version)` of each index package that an install of `targets` takes."""
        if self.uv:
            wanted = scratch / "requirements.in"
            wanted.write_text("".join(f"{target}\n" for target in targets))
            locked = scratch / "requirements.txt"
            command = [
                "uv", "pip", "compile", str(wanted), "--python", self.python, "--quiet",
                "--no-header", "--no-annotate", ONLY_WHEELS, "-c", str(plain), "-o", str(locked),
            ]  # fmt: skip
            subprocess.run(command, check=True)
            found = (PIN.match(line.strip()) for line in locked.read_text().splitlines())
            return [(pin[1], pin[2]) for pin in found if pin is not None]
        report = scratch / "report.json"
        command = self.pip(
            "install", "--dry-run", "--ignore-installed", "--quiet", ONLY_WHEELS,
            "--report", str(report), "-c", str(plain), *targets,
        )  # fmt: skip
        subprocess.run(command, check=True)
        return [
            (item["metadata"]["name"], item["metadata"]["version"])
            for item in json.loads(report.read_text())["install"]
            if not item["download_info"]["url"].startswith("file:")
        ]


def installer(python: str, choice: str, no_cache: bool) -> Installer:
    """Installer of `python`: pip when it has pip, uv otherwise, or the one `choice` names."""
    if choice == "auto":
        probe = subprocess.run([python, "-m", "pip", "--version"], check=False, capture_output=True)
        if probe.returncode == 0:
            choice = "pip"
        elif shutil.which("uv"):
            choice = "uv"
        else:
            raise SystemExit(f"{python} has no pip and uv is not on PATH")
    return Installer(python, choice == "uv", no_cache)


def resolve(
    tool: Installer, constraints: Path, pins: Sequence[Pin], targets: Sequence[str]
) -> list[Pin]:
    """Pins of every package that an install of `targets` takes from the index."""
    by_key = {pin.key: pin for pin in pins}
    with tempfile.TemporaryDirectory() as scratch:
        plain = Path(scratch) / "constraints.txt"
        plain.write_text("".join(f"{pin.requirement()}\n" for pin in pins))
        found = tool.resolved(plain, targets, Path(scratch))
    resolved, missing = [], []
    for name, version in found:
        pin = by_key.get((canonical(name), version))
        if pin is None:
            missing.append(f"{name}=={version}")
        else:
            resolved.append(pin)
    if missing:
        raise SystemExit(
            f"{constraints.name} does not pin {', '.join(sorted(missing))}. Add each pin and run "
            "python tools/maintenance/hash_constraints.py"
        )
    unhashed = [pin.requirement() for pin in resolved if not pin.hashes]
    if unhashed:
        raise SystemExit(f"{constraints.name} has no hash for {', '.join(unhashed)}")
    return resolved


def install(arguments: argparse.Namespace) -> None:
    """Install the resolved pins with their hashes, then the local files, then run pip check."""
    constraints = arguments.constraints
    pins = parse(constraints.read_text())
    wheels = list(arguments.requirements)
    targets = list(wheels)
    if arguments.project is not None:
        targets += project_requirements(arguments.project, arguments.extras)
    if not targets:
        raise SystemExit("name --project or a wheel to install")
    tool = installer(arguments.python, arguments.installer, arguments.no_cache)
    resolved = resolve(tool, constraints, pins, targets)
    with tempfile.TemporaryDirectory() as scratch:
        hashed = Path(scratch) / "requirements.txt"
        hashed.write_text(render([], [Pin(p.name, p.version, None, p.hashes) for p in resolved]))
        command = tool.install(ONLY_WHEELS, "--require-hashes", "--no-deps", "-r", str(hashed))
        subprocess.run(command, check=True)
    # A named requirement is installed by the hashed step. Only a local file is left.
    local = [
        path
        for path in (re.sub(r"\[[^\]]*\]$", "", wheel) for wheel in wheels)
        if Path(path).is_file()
    ]
    if arguments.project is not None:
        project = str(arguments.project)
        local.extend(["-e", project] if arguments.editable else [project])
    if local:
        subprocess.run(tool.install("--no-deps", "--no-build-isolation", *local), check=True)
    subprocess.run(tool.pip("check"), check=True)


def main(argv: Sequence[str] | None = None) -> None:
    """Parse the command line and install."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "requirements", nargs="*", help="wheel files with optional [extras], or pinned names"
    )
    parser.add_argument("--project", type=Path, help="project directory to install")
    parser.add_argument("--extras", default="", help="comma-separated extras of --project")
    parser.add_argument("--editable", action="store_true", help="install --project editable")
    parser.add_argument("--python", default=sys.executable, help="interpreter to install into")
    parser.add_argument("--constraints", type=Path, default=CONSTRAINTS)
    parser.add_argument("--no-cache", action="store_true", help="install without the cache")
    parser.add_argument(
        "--installer",
        choices=("auto", "pip", "uv"),
        default="auto",
        help="pip when the interpreter has it and uv otherwise (auto), or the one named",
    )
    arguments = parser.parse_args(argv)
    arguments.extras = [extra for extra in arguments.extras.split(",") if extra]
    if arguments.editable and arguments.project is None:
        parser.error("--editable needs --project")
    install(arguments)


if __name__ == "__main__":
    main()
