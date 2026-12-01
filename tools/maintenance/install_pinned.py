"""Install the checkout, a wheel or a tool with only the hashed pins of `constraints-dev.txt`.

`python tools/maintenance/install_pinned.py --project . --extras dev --editable` resolves the
project's build and runtime requirements and the extras against the pins, installs exactly the
resolved packages in pip's hash-checking mode, then installs the project with `--no-deps
--no-build-isolation` and runs `pip check`. A positional wheel, with optional `[extras]`, is
installed the same way, and a positional name such as `build` installs that pin. The script
fails when the resolution needs a package that the constraints do not pin.

pip turns hash-checking mode on for an install whose constraints carry a hash, and that mode
refuses the unpinned project itself, so one `pip install -c` cannot install against hashed pins.
The script imports only the standard library: it runs before anything is installed.
"""

from __future__ import annotations

import argparse
import json
import re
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
        return canonical(self.name), self.version

    def requirement(self) -> str:
        marker = f" ; {self.marker}" if self.marker else ""
        return f"{self.name}=={self.version}{marker}"


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def logical_lines(text: str) -> list[str]:
    """Return the lines with each backslash continuation joined, without comments."""
    joined = re.sub(r"\\\n", " ", text)
    lines = []
    for line in joined.splitlines():
        stripped = line.split(" #", 1)[0].strip()
        if stripped and not stripped.startswith("#"):
            lines.append(stripped)
    return lines


def parse(text: str) -> list[Pin]:
    """Parse constraints in pip-compile's hashed format."""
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
    """Write pins in pip-compile's hashed format, after the header comment lines."""
    lines = list(header)
    for pin in pins:
        lines.append(f"{pin.requirement()} \\")
        hashes = [f"    --hash=sha256:{digest}" for digest in pin.hashes]
        lines.extend(f"{line} \\" for line in hashes[:-1])
        lines.append(hashes[-1])
    return "\n".join(lines) + "\n"


def header(text: str) -> list[str]:
    lines = []
    for line in text.splitlines():
        if not line.startswith("#"):
            break
        lines.append(line)
    return lines


def project_requirements(project: Path, extras: Sequence[str]) -> list[str]:
    """Return the project's build, runtime and extra requirements, expanding its own extras."""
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


def resolve(
    python: str, constraints: Path, pins: Sequence[Pin], targets: Sequence[str]
) -> list[Pin]:
    """Return the pins of every package pip would install for `targets` with `python`."""
    by_key = {pin.key: pin for pin in pins}
    with tempfile.TemporaryDirectory() as scratch:
        plain = Path(scratch) / "constraints.txt"
        plain.write_text("".join(f"{pin.requirement()}\n" for pin in pins))
        report = Path(scratch) / "report.json"
        command = [
            python, "-m", "pip", "install", "--dry-run", "--ignore-installed", "--quiet",
            "--report", str(report), "-c", str(plain), *targets,
        ]  # fmt: skip
        subprocess.run(command, check=True)
        installs = json.loads(report.read_text())["install"]
    resolved, missing = [], []
    for item in installs:
        if item["download_info"]["url"].startswith("file:"):
            continue
        metadata = item["metadata"]
        pin = by_key.get((canonical(metadata["name"]), metadata["version"]))
        if pin is None:
            missing.append(f"{metadata['name']}=={metadata['version']}")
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
    constraints = arguments.constraints
    pins = parse(constraints.read_text())
    wheels = list(arguments.requirements)
    targets = list(wheels)
    if arguments.project is not None:
        targets += project_requirements(arguments.project, arguments.extras)
    if not targets:
        raise SystemExit("name --project or a wheel to install")
    pip = [
        arguments.python,
        "-m",
        "pip",
        "install",
        *(["--no-cache-dir"] if arguments.no_cache else []),
    ]
    resolved = resolve(arguments.python, constraints, pins, targets)
    with tempfile.TemporaryDirectory() as scratch:
        hashed = Path(scratch) / "requirements.txt"
        hashed.write_text(render([], [Pin(p.name, p.version, None, p.hashes) for p in resolved]))
        subprocess.run([*pip, "--require-hashes", "--no-deps", "-r", str(hashed)], check=True)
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
        subprocess.run([*pip, "--no-deps", "--no-build-isolation", *local], check=True)
    subprocess.run([arguments.python, "-m", "pip", "check"], check=True)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "requirements", nargs="*", help="wheel files with optional [extras], or pinned names"
    )
    parser.add_argument("--project", type=Path, help="project directory to install")
    parser.add_argument("--extras", default="", help="comma-separated extras of --project")
    parser.add_argument("--editable", action="store_true", help="install --project editable")
    parser.add_argument("--python", default=sys.executable, help="interpreter to install into")
    parser.add_argument("--constraints", type=Path, default=CONSTRAINTS)
    parser.add_argument("--no-cache", action="store_true", help="pass --no-cache-dir to pip")
    arguments = parser.parse_args(argv)
    arguments.extras = [extra for extra in arguments.extras.split(",") if extra]
    if arguments.editable and arguments.project is None:
        parser.error("--editable needs --project")
    install(arguments)


if __name__ == "__main__":
    main()
