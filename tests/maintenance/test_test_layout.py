"""Tests share fixtures through helper modules, and no module under tests/ imports a test module."""

from __future__ import annotations

import ast
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def module_name(path: Path, top: Path = ROOT) -> str:
    """Return the dotted module name of a file under `top`."""
    parts = list(path.relative_to(top).with_suffix("").parts)
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def imported(path: Path, top: Path = ROOT) -> set[str]:
    """Return every module `path` imports, with relative imports resolved."""
    package = module_name(path, top).rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".")
                parts = parts[: len(parts) - node.level + 1]
                base = ".".join(parts + ([base] if base else []))
            found.add(base)
            # `from package import name` imports a module only when `name` is one.
            found.update(
                f"{base}.{alias.name}"
                for alias in node.names
                if (top.joinpath(*base.split("."), alias.name + ".py")).is_file()
            )
    return found


def is_test_module(name: str) -> bool:
    """Return whether the dotted module `name` is a test module under tests/."""
    return name.startswith("tests.") and name.rsplit(".", 1)[1].startswith("test_")


def cross_imports(top: Path = ROOT) -> list[str]:
    """Return each module under tests/ that imports a `test_*` module, as `importer -> imported`."""
    found = []
    for path in sorted((top / "tests").rglob("*.py")):
        own = module_name(path, top)
        found.extend(
            f"{own} -> {name}"
            for name in sorted(imported(path, top))
            if is_test_module(name) and name != own
        )
    return found


class TestLayoutTests(unittest.TestCase):
    def test_no_test_module_imports_another(self) -> None:
        self.assertEqual(cross_imports(), [])

    def test_the_check_finds_absolute_relative_and_helper_imports(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            top = Path(folder)
            package = top / "tests" / "maintenance"
            package.mkdir(parents=True)
            for name in ("test_b", "test_c", "test_d"):
                (package / f"{name}.py").write_text("")
            (package / "fixtures.py").write_text("def test_profile(): ...\n")
            (package / "helper.py").write_text("from . import test_d\n")
            (package / "test_a.py").write_text(
                "from tests.maintenance import test_b\n"
                "from .test_c import name\n"
                "from .fixtures import test_profile\n"
            )
            self.assertEqual(
                cross_imports(top),
                [
                    "tests.maintenance.helper -> tests.maintenance.test_d",
                    "tests.maintenance.test_a -> tests.maintenance.test_b",
                    "tests.maintenance.test_a -> tests.maintenance.test_c",
                ],
            )
