"""Check of the import boundaries between the narwhal packages."""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src/narwhal"
ENGINE_TERMS = re.compile(
    r"vllm|nixl|sglang|mooncake|kv_transfer_params|bootstrap_room|llama|id_slot", re.I
)
TEXT_TOKENS = {tokenize.NAME, tokenize.STRING, getattr(tokenize, "FSTRING_MIDDLE", tokenize.STRING)}
BACKEND_IMPORT = re.compile(r"^\s*(?:from|import)\s+(?:narwhal|\.+)\.?backends\.\w", re.M)
STANDALONE = (
    "backends/sglang/probe_reader.py",
    "backends/sglang/transfer_measure.py",
    "backends/trtllm/probe_reader.py",
    "backends/vllm/inspections.py",
    "backends/vllm/probe_reader.py",
    "deployment/kubernetes_gate.py",
    "deployment/launch_engine/accelerators.py",
    "deployment/launch_engine/checkpoint.py",
    "deployment/launch_engine/pod.py",
    "deployment/launch_engine/verdict.py",
    "deployment/model_host.py",
)
LOAD, CALL, TYPE = "load", "call", "type"


@dataclass(frozen=True)
class Rule:
    """Import boundary: modules that must not import, or load, the forbidden modules."""

    name: str
    sources: tuple[str, ...]
    forbidden: tuple[str, ...]
    loads: bool = False
    allowed: tuple[tuple[str, str], ...] = ()


RULES = (
    Rule(
        "profiling/ and diagnostics/ import runtime/ only for the control token",
        ("narwhal.profiling", "narwhal.diagnostics"),
        ("narwhal.runtime",),
        allowed=(
            ("narwhal.diagnostics.bundle", "narwhal.runtime.control_token"),
            ("narwhal.profiling.probe.drain", "narwhal.runtime.control_token"),
        ),
    ),
    Rule(
        "runtime/ imports serving/ at run time only for Membership in runtime/state.py",
        ("narwhal.runtime",),
        ("narwhal.serving",),
        allowed=(("narwhal.runtime.state", "narwhal.serving.router.membership"),),
    ),
    Rule(
        "scheduling/control.py and serving/policy.py load no router construction",
        ("narwhal.scheduling.control", "narwhal.serving.policy"),
        ("narwhal.serving.router", "narwhal.serving.app"),
        loads=True,
    ),
    Rule(
        "the stage runner, deploy inputs, CRD schema and fleet environment load no SSH client",
        (
            "narwhal.deployment.pipeline.commands",
            "narwhal.deployment.spec.fleet_env",
            "narwhal.deployment.spec.fleet_resource",
            "narwhal.deployment.spec.inputs",
            "narwhal.deployment.pipeline.runner",
        ),
        ("narwhal.deployment.spec.hosts", "narwhal.deployment.ssh.target"),
        loads=True,
    ),
    Rule(
        "the router loads no profiling probe",
        ("narwhal.cli", "narwhal.serving"),
        ("narwhal.profiling.probe",),
        loads=True,
    ),
)


@dataclass(frozen=True)
class Import:
    """One import of a module, with the time at which it runs."""

    module: str
    names: tuple[str, ...]
    when: str


def coupled(path: Path) -> bool:
    """Whether a file imports an engine backend or names an engine-specific term."""
    text = path.read_text()
    if BACKEND_IMPORT.search(text):
        return True
    tokens = tokenize.generate_tokens(io.StringIO(text).readline)
    return any(token.type in TEXT_TOKENS and ENGINE_TERMS.search(token.string) for token in tokens)


def modules(source: Path) -> dict[str, Path]:
    """File of each module under the source directory, by dotted name."""
    found = {}
    for path in sorted(source.rglob("*.py")):
        parts = (source.name, *path.relative_to(source).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        found[".".join(parts)] = path
    return found


def _type_checking(node: ast.If) -> bool:
    """Whether an if statement tests TYPE_CHECKING."""
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def imports(name: str, path: Path, known: dict[str, Path]) -> list[Import]:
    """Imports of a module, each marked as run at load, at call or for type checking."""
    package = name if path.name == "__init__.py" else name.rpartition(".")[0]
    found: list[Import] = []

    def visit(node: ast.AST, when: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.If) and _type_checking(child):
                for statement in child.body:
                    visit_one(statement, TYPE)
                for statement in child.orelse:
                    visit_one(statement, when)
            else:
                visit_one(child, when)

    def visit_one(node: ast.AST, when: str) -> None:
        if isinstance(node, ast.Import):
            found.extend(Import(alias.name, (), when) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")
                base = base[: len(base) - node.level + 1]
                target = ".".join([*base, *([node.module] if node.module else [])])
            else:
                target = node.module or ""
            names = tuple(alias.name for alias in node.names)
            submodules = [name for name in names if f"{target}.{name}" in known]
            if len(submodules) < len(names):
                found.append(Import(target, names, when))
            found.extend(Import(f"{target}.{name}", (), when) for name in submodules)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            visit(node, CALL if when == LOAD else when)
        else:
            visit(node, when)

    visit(ast.parse(path.read_text(), str(path)), LOAD)
    return found


def _under(module: str, prefixes: tuple[str, ...]) -> bool:
    """Whether a module is one of the prefixes or lies under one."""
    return any(module == prefix or module.startswith(prefix + ".") for prefix in prefixes)


def _loaded(module: str, graph: dict[str, list[Import]]) -> dict[str, str]:
    """Modules loaded when a module is imported, each with the module that loads it."""
    seen = {module: ""}
    pending = [module]
    while pending:
        current = pending.pop()
        parts = current.split(".")
        targets = [".".join(parts[:end]) for end in range(1, len(parts))]
        targets += [item.module for item in graph.get(current, ()) if item.when == LOAD]
        for target in targets:
            if target in graph and target not in seen:
                seen[target] = current
                pending.append(target)
    return seen


def rule_violations(rule: Rule, graph: dict[str, list[Import]]) -> list[str]:
    """Imports or loads that break a rule."""
    failures: list[str] = []
    for module in sorted(name for name in graph if _under(name, rule.sources)):
        if rule.loads:
            for target, importer in sorted(_loaded(module, graph).items()):
                if (
                    _under(target, rule.forbidden)
                    and not _under(importer, rule.forbidden)
                    and (importer, target) not in rule.allowed
                ):
                    failures.append(f"{module} loads {target}, through {importer}: {rule.name}")
            continue
        failures.extend(
            f"{module} imports {item.module}: {rule.name}"
            for item in graph[module]
            if item.when != TYPE
            and _under(item.module, rule.forbidden)
            and (module, item.module) not in rule.allowed
        )
    return failures


def standalone_violations(path: Path) -> list[str]:
    """Imports of a file from outside the standard library."""
    failures: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = ["." * node.level + (node.module or "")]
        else:
            continue
        failures.extend(
            name
            for name in names
            if name != "__future__" and name.split(".")[0] not in sys.stdlib_module_names
        )
    return failures


def subpackage_violations(graph: dict[str, list[Import]], known: dict[str, Path]) -> list[str]:
    """Imports of a name from a nested module that does not define it."""
    defined: dict[str, set[str]] = {}
    failures: list[str] = []
    for module, items in sorted(graph.items()):
        for item in items:
            target = item.module
            if target.count(".") < 3 or target not in known or known[target].name == "__init__.py":
                continue
            if target not in defined:
                defined[target] = _definitions(known[target])
            failures.extend(
                f"{module} imports {name} from {target}, which does not define it"
                for name in item.names
                if name not in defined[target] and f"{target}.{name}" not in known
            )
    return failures


def _definitions(path: Path) -> set[str]:
    """Names defined at the top level of a file."""
    names = set()
    for node in ast.parse(path.read_text(), str(path)).body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                names.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
    return names


def violations(source: Path = SOURCE) -> list[str]:
    """Every boundary violation under the source directory."""
    known = modules(source)
    graph = {name: imports(name, path, known) for name, path in known.items()}
    root = source.parent
    failures = [
        f"{path.relative_to(root)}: engine-specific code outside backends/"
        for path in sorted(source.rglob("*.py"))
        if "backends" not in path.relative_to(source).parts[:1] and coupled(path)
    ]
    for rule in RULES:
        failures.extend(rule_violations(rule, graph))
    for relative in STANDALONE:
        path = source / relative
        if not path.is_file():
            failures.append(f"{source.name}/{relative}: standalone module is missing")
            continue
        failures.extend(
            f"{source.name}/{relative} imports {name}: standalone modules import only the "
            "standard library"
            for name in standalone_violations(path)
        )
    failures.extend(subpackage_violations(graph, known))
    return failures


def main(source: Path = SOURCE) -> int:
    """Print the boundary violations and return 1 when there are any."""
    failures = violations(source)
    for line in failures:
        print(line, file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
