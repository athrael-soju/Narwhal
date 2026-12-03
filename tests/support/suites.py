"""Build a small repository tree for the suite checker to read."""

from __future__ import annotations

from pathlib import Path

INVENTORY = """\
| ID | Behaviour | Boundary | Source |
| --- | --- | --- | --- |
| ABC-001 | Adds. | `add` | docs/Add.md |
| ABC-002 | Subtracts. | `sub` | docs/Add.md |

## Retired IDs

- `ABC-002`: merged into ABC-001
"""


def write_suite(root: Path, files: dict[str, str], *, source_lines: int = 100) -> Path:
    """Write `files` under `root/tests`, beside a `pkg` source package and its inventory."""
    source = root / "src" / "narwhal" / "pkg"
    source.mkdir(parents=True)
    (source / "mod.py").write_text("x = 1\n" * source_lines, encoding="utf-8")
    inventory = root / "tests" / "inventory"
    inventory.mkdir(parents=True)
    (inventory / "pkg.md").write_text(INVENTORY, encoding="utf-8")
    for name, text in files.items():
        path = root / "tests" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def function_source(
    name: str = "test_adds", *, marker: str = '"ABC-001"', body: str = "assert 1 + 1 == 2"
) -> str:
    """Return the source of one marked test function."""
    mark = f"@pytest.mark.behaviour({marker})\n" if marker else ""
    return f"{mark}def {name}():\n    {body}\n"
