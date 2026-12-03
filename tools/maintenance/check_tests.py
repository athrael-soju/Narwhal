"""Check the test suite against its rules: budgets, named behaviours and shared helpers."""

from __future__ import annotations

import argparse
import ast
import re
import sys
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE_LINES = 400
LINES_PER_SOURCE_LINE = 0.6
BEHAVIOUR_ID = re.compile(r"^\|\s*([A-Z]+-\d+)\s*\|", re.MULTILINE)
RETIRED_ID = re.compile(r"^[-*]\s*`?([A-Z]+-\d+)`?\s*:", re.MULTILINE)
RETIRED_HEADING = "## Retired IDs"
# Shared helpers live here; a package's own tests hold test functions only.
SHARED = ("support", "inventory", "data")


def line_count(paths: Iterator[Path]) -> int:
    """Return the total number of lines in the Python files of `paths`."""
    return sum(len(path.read_text(encoding="utf-8").splitlines()) for path in paths)


def source_files(root: Path, package: str) -> Iterator[Path]:
    """Yield the source files that the tests in `tests/<package>` cover."""
    if package == "core":
        return (root / "src" / "narwhal").glob("*.py")
    if package == "tools":
        return (root / "tools").rglob("*.py")
    return (root / "src" / "narwhal" / package).rglob("*.py")


def inventory_ids(root: Path) -> set[str]:
    """Return the behaviour IDs the inventories hold and have not retired."""
    live: set[str] = set()
    for page in sorted((root / "tests" / "inventory").glob("*.md")):
        text = page.read_text(encoding="utf-8")
        tables, _, retired = text.partition(RETIRED_HEADING)
        live |= set(BEHAVIOUR_ID.findall(tables)) - set(RETIRED_ID.findall(retired))
    return live


def marked_ids(decorators: list[ast.expr]) -> list[str] | None:
    """Return the IDs of a `pytest.mark.behaviour(...)` decorator, or None without one."""
    for decorator in decorators:
        if (
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr == "behaviour"
        ):
            return [
                arg.value
                for arg in decorator.args
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            ]
    return None


def is_fixture(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return whether `node` carries a `pytest.fixture` decorator."""
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Attribute) and target.attr == "fixture":
            return True
        if isinstance(target, ast.Name) and target.id == "fixture":
            return True
    return False


def private(node: ast.Import | ast.ImportFrom) -> list[str]:
    """Return the private names that `node` imports from the code under test."""
    if isinstance(node, ast.Import):
        names = [alias.name for alias in node.names]
    else:
        names = [f"{node.module}.{alias.name}" for alias in node.names]
    return [
        name
        for name in names
        if name.split(".")[0] in ("narwhal", "tools")
        and any(p.startswith("_") for p in name.split("."))
    ]


def module_problems(path: Path, name: str, ids: set[str], bodies: dict[str, str]) -> list[str]:
    """Return the rule violations of one test module, recording each test body in `bodies`."""
    text = path.read_text(encoding="utf-8")
    problems = []
    lines = len(text.splitlines())
    if lines > MODULE_LINES:
        problems.append(f"{name}: {lines} lines, over the limit of {MODULE_LINES}")
    for node in ast.parse(text).body:
        if isinstance(node, ast.Import | ast.ImportFrom):
            problems += [
                f"{name}:{node.lineno}: imports private name {found}" for found in private(node)
            ]
            continue
        if isinstance(node, ast.ClassDef):
            problems.append(f"{name}:{node.lineno}: class {node.name}; tests are functions")
            continue
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        where = f"{name}:{node.lineno}: {node.name}"
        if is_fixture(node) or not node.name.startswith("test_"):
            problems.append(f"{where} is a helper; shared helpers live in tests/support")
            continue
        found = marked_ids(node.decorator_list)
        if not found:
            problems.append(f"{where} names no behaviour")
        problems += [
            f"{where} names {unknown}, which no inventory holds"
            for unknown in sorted(set(found or []) - ids)
        ]
        body = ast.dump(ast.Module(body=node.body, type_ignores=[]))
        if body in bodies:
            problems.append(f"{where} repeats the body of {bodies[body]}")
        else:
            bodies[body] = where
    return problems


def problems(root: Path) -> list[str]:
    """Return every rule violation of the suite under `root`."""
    tests = root / "tests"
    ids = inventory_ids(root)
    found: list[str] = []
    bodies: dict[str, str] = {}
    packages = sorted(p for p in tests.iterdir() if p.is_dir() and p.name not in SHARED)
    found += [
        f"tests/{path.name}: a test module belongs in tests/<package>"
        for path in sorted(tests.glob("test_*.py"))
    ]
    for package in packages:
        modules = sorted(package.rglob("*.py"))
        for path in modules:
            if path.name == "__init__.py":
                continue
            found += module_problems(path, path.relative_to(root).as_posix(), ids, bodies)
        allowed = int(line_count(source_files(root, package.name)) * LINES_PER_SOURCE_LINE)
        held = line_count(iter(modules))
        if held > allowed:
            found.append(
                f"tests/{package.name}: {held} lines, over its budget of {allowed} "
                f"({LINES_PER_SOURCE_LINE} per source line)"
            )
    for path in sorted((tests / "support").rglob("*.py")) if (tests / "support").is_dir() else []:
        lines = len(path.read_text(encoding="utf-8").splitlines())
        if lines > MODULE_LINES:
            name = path.relative_to(root).as_posix()
            found.append(f"{name}: {lines} lines, over the limit of {MODULE_LINES}")
    return found


def main(argv: list[str] | None = None) -> int:
    """Print each violation and return 1 when there is one."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root")
    args = parser.parse_args(argv)
    found = problems(args.root)
    for problem in found:
        print(problem, file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
