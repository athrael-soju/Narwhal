"""Label issues and pull requests with the live tests and engines they need."""

from __future__ import annotations

import argparse
import ast
import base64
import json
import re
import subprocess
from collections.abc import Collection, Iterable
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote

REPOSITORY = "narwhal-inference/Narwhal"
NONE = "test: CPU only"
SINGLE_GPU = "test: local fleet on 1 GPU"
FLEET = "test: deploy and split requests"
ROLE_SWITCH = "test: role switch under load"
BENCHMARK = "test: benchmark before and after"
PASSED = "test: GPU results accepted"
WAIVED = "test: GPU test waived"
TESTS = {SINGLE_GPU, FLEET, ROLE_SWITCH, BENCHMARK}
PATHS = (
    ("src/narwhal/serving/", NONE),
    ("src/narwhal/observability/", NONE),
    ("src/narwhal/dev/", SINGLE_GPU),
    ("src/narwhal/scheduling/", ROLE_SWITCH),
    ("src/narwhal/runtime/", ROLE_SWITCH),
    ("src/", FLEET),
    ("deploy/", FLEET),
    ("Dockerfile", FLEET),
)
ALL_ENGINES = "all engines"
BACKENDS = {
    "vllm": "vLLM",
    "sglang": "SGLang",
    "trtllm": "TensorRT-LLM",
    "llamacpp": "llama.cpp",
}
FLEET_ENGINES = {"vLLM", "SGLang", "TensorRT-LLM"}
PACKAGES = re.compile(r"\bPackages?: ((?:`[^`\n]+`(?:, and |, | and )?)+)")
NO_GPU_TIME = re.compile(r"^## GPU fleet time\s+None\b", re.M)


def api(path: str, *arguments: str) -> Any:
    """GitHub API response for a path in the repository."""
    result = subprocess.run(
        ["gh", "api", f"repos/{REPOSITORY}/{path}", *arguments],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    return json.loads(result.stdout)


def pages(path: str) -> list[Any]:
    """All pages of a GitHub API response."""
    return api(path, "--paginate", "--slurp")


def changed_files(number: int) -> list[dict[str, Any]]:
    """Files changed by a pull request."""
    return [file for page in pages(f"pulls/{number}/files?per_page=100") for file in page]


def paths(files: Iterable[dict[str, Any]]) -> set[str]:
    """Current and previous paths of the changed files."""
    return {
        file[key] for file in files for key in ("filename", "previous_filename") if file.get(key)
    }


def _call_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _pure_expr(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant | ast.Name):
        return True
    if isinstance(node, ast.Attribute):
        return _pure_expr(node.value)
    if isinstance(node, ast.Subscript):
        return _pure_expr(node.value) and _pure_expr(node.slice)
    return False


def _doc_string(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value != "==SUPPRESS=="
    if isinstance(node, ast.JoinedStr):
        return all(
            (isinstance(part, ast.Constant) and isinstance(part.value, str))
            or (isinstance(part, ast.FormattedValue) and _pure_expr(part.value))
            for part in node.values
        )
    return False


def _doc_keyword(call_name: str, kw: ast.keyword) -> bool:
    if kw.arg is None:
        return False
    if _doc_string(kw.value):
        if call_name == "Field" and kw.arg == "description":
            return True
        if call_name == "add_argument" and kw.arg == "help":
            return True
        if call_name == "add_parser" and kw.arg in {"help", "description", "epilog"}:
            return True
        if call_name == "ArgumentParser" and kw.arg in {"description", "epilog"}:
            return True
    return (
        call_name == "ArgumentParser"
        and kw.arg in {"description", "epilog"}
        and isinstance(kw.value, ast.Name)
        and kw.value.id == "__doc__"
    )


def _strip_doc_statements(body: list[ast.stmt], *, allow_empty: bool = False) -> list[ast.stmt]:
    kept = [
        stmt
        for stmt in body
        if not (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        )
    ]
    if not kept and not allow_empty:
        return [ast.Pass()]
    return kept


class _RuntimeAst(ast.NodeTransformer):
    """AST normalizer that strips docstrings and CLI or schema description strings."""

    def visit_Module(self, node: ast.Module) -> ast.Module:
        self.generic_visit(node)
        node.body = _strip_doc_statements(node.body, allow_empty=True)
        return node

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.ClassDef:
        self.generic_visit(node)
        node.body = _strip_doc_statements(node.body)
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        self.generic_visit(node)
        node.body = _strip_doc_statements(node.body)
        return node

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AsyncFunctionDef:
        self.generic_visit(node)
        node.body = _strip_doc_statements(node.body)
        return node

    def visit_Call(self, node: ast.Call) -> ast.Call:
        self.generic_visit(node)
        name = _call_name(node.func)
        if name in {"Field", "add_argument", "add_parser", "ArgumentParser"}:
            node.keywords = [kw for kw in node.keywords if not _doc_keyword(name, kw)]
        return node


def same_runtime_ast(before: str, after: str) -> bool:
    """Whether two Python files share an AST apart from comments, docstrings, and help text."""
    try:
        before_tree = _RuntimeAst().visit(ast.parse(before))
        after_tree = _RuntimeAst().visit(ast.parse(after))
    except SyntaxError:
        return False
    return ast.dump(before_tree) == ast.dump(after_tree)


def file_source(path: str, ref: str) -> str | None:
    """UTF-8 text of a repository file at a commit, or None if unavailable."""
    quoted = "/".join(quote(part, safe="") for part in PurePosixPath(path).parts)
    try:
        payload = api(f"contents/{quoted}?ref={quote(ref, safe='')}")
    except subprocess.CalledProcessError:
        return None
    if not isinstance(payload, dict) or payload.get("encoding") != "base64":
        return None
    try:
        return base64.b64decode(payload["content"]).decode("utf-8")
    except (KeyError, ValueError):
        return None


def _doc_only_python(
    file: dict[str, Any], base_sha: str, head_sha: str, *, include_non_src: bool = False
) -> bool:
    name = file.get("filename", "")
    in_scope = (
        name.endswith(".py")
        if include_non_src
        else (name.startswith("src/") and name.endswith(".py"))
    )
    if (
        not (base_sha and head_sha)
        or file.get("status") != "modified"
        or file.get("previous_filename")
        or not in_scope
    ):
        return False
    before = file_source(name, base_sha)
    after = file_source(name, head_sha)
    return before is not None and after is not None and same_runtime_ast(before, after)


def runtime_paths(
    files: Iterable[dict[str, Any]],
    *,
    base_sha: str = "",
    head_sha: str = "",
    include_non_src: bool = False,
) -> set[str]:
    """Changed file paths excluding modified Python files with identical runtime ASTs."""
    entries = list(files)
    ignored = {
        file["filename"]
        for file in entries
        if file.get("filename")
        and _doc_only_python(file, base_sha, head_sha, include_non_src=include_non_src)
    }
    return {
        file[key]
        for file in entries
        if file.get("filename") not in ignored
        for key in ("filename", "previous_filename")
        if file.get(key)
    }


def needed(names: Iterable[str]) -> set[str]:
    """Live test labels for the changed files."""
    return {
        next((label for prefix, label in PATHS if name.startswith(prefix)), NONE)
        for name in names
        if not name.endswith(".md")
    } - {NONE}


def documentation(names: Iterable[str]) -> bool:
    """Whether every path is documentation."""
    return all(name.endswith(".md") or name.startswith("docs/") for name in names)


def engines(names: Iterable[str], current: set[str]) -> set[str]:
    """Engine labels for the changed files and the current labels."""
    found = current & {ALL_ENGINES, *BACKENDS.values()} | {
        label
        for name in names
        for folder, label in BACKENDS.items()
        if name.startswith(f"src/narwhal/backends/{folder}/") and not name.endswith(".md")
    }
    if ALL_ENGINES in found or found >= FLEET_ENGINES:
        return found - FLEET_ENGINES | {ALL_ENGINES}
    return found


def label_changes(
    current: set[str], names: Collection[str], runtime: Collection[str] | None = None
) -> tuple[set[str], set[str]]:
    """Missing and outdated test and engine labels of a pull request."""
    if WAIVED in current:
        return set(), set()
    active = names if runtime is None else runtime
    tests = needed(active) | current & TESTS
    if not tests and not documentation(names):
        tests = {NONE}
    wanted = tests | engines(active, current)
    return wanted - current, current & {NONE, *FLEET_ENGINES} - wanted


def _base_synced_paths(accepted_sha: str, base_sha: str, pr_paths: Collection[str]) -> set[str]:
    try:
        base_cmp = api(f"compare/{quote(accepted_sha, safe='')}...{quote(base_sha, safe='')}")
    except subprocess.CalledProcessError:
        return set()
    if not isinstance(base_cmp, dict):
        return set()
    base_files = base_cmp.get("files")
    if not isinstance(base_files, list) or len(base_files) >= 300:
        return set()
    return paths(base_files) - set(pr_paths)


def _unchanged_since_accepted(
    number: int,
    sha: str,
    accepted: str,
    head_branch: str,
    *,
    base_sha: str = "",
    pr_paths: Collection[str] | None = None,
) -> bool:
    if not head_branch:
        return False
    prior = [
        (run["created_at"], run["head_sha"])
        for page in pages(
            f"actions/runs?branch={quote(head_branch, safe='')}&event=pull_request&per_page=100"
        )
        for run in page["workflow_runs"]
        if run.get("created_at", "") < accepted
        and run.get("head_sha")
        and run["head_sha"] != sha
        and (
            not run.get("pull_requests")
            or any(pr.get("number") == number for pr in run["pull_requests"])
        )
    ]
    if not prior:
        return False
    _, accepted_sha = max(prior)
    try:
        comparison = api(f"compare/{quote(accepted_sha, safe='')}...{quote(sha, safe='')}")
    except subprocess.CalledProcessError:
        return False
    if not isinstance(comparison, dict) or comparison.get("status") not in {"ahead", "identical"}:
        return False
    files = comparison.get("files")
    if not isinstance(files, list) or len(files) >= 300:
        return False
    synced = (
        _base_synced_paths(accepted_sha, base_sha, pr_paths)
        if base_sha and pr_paths is not None
        else set()
    )
    branch_files = [file for file in files if not (paths([file]) <= synced)]
    active = runtime_paths(branch_files, base_sha=accepted_sha, head_sha=sha, include_non_src=True)
    return all(
        name.startswith(("docs/", "changelog.d/")) or name.endswith(".md") for name in active
    )


def acceptance_status(
    number: int,
    sha: str,
    *,
    head_branch: str = "",
    base_sha: str = "",
    pr_paths: Collection[str] | None = None,
) -> str:
    """Acceptance status of live test results for the head commit."""
    events = [event for page in pages(f"issues/{number}/timeline?per_page=100") for event in page]
    accepted = max(
        (
            event["created_at"]
            for event in events
            if event.get("event") == "labeled" and event["label"]["name"] == PASSED
        ),
        default="",
    )
    if not accepted:
        return "missing"
    if any(
        event.get("event") == "head_ref_force_pushed" and event["created_at"] >= accepted
        for event in events
    ):
        return "force_pushed"
    # Git lets authors set any commit date, so use the time of the commit's first workflow run.
    runs = [
        run["created_at"]
        for page in pages(f"actions/runs?head_sha={sha}&event=pull_request&per_page=100")
        for run in page["workflow_runs"]
    ]
    if not runs:
        return "no_run"
    if min(runs) >= accepted:
        if _unchanged_since_accepted(
            number, sha, accepted, head_branch, base_sha=base_sha, pr_paths=pr_paths
        ):
            return "accepted"
        return "outdated"
    return "accepted"


def passed_on_head(number: int, sha: str) -> bool:
    """Whether live test results were accepted after the last push."""
    return acceptance_status(number, sha) == "accepted"


def issue_labels(body: str) -> set[str]:
    """Test and engine labels for the packages listed in an issue."""
    names = [
        name if PurePosixPath(name).suffix else name.rstrip("/") + "/"
        for line in PACKAGES.findall(body)
        for name in re.findall(r"`([^`]+)`", line)
    ]
    tests = needed(names)
    # Benchmark tasks change only files in tools/ but still need a fleet.
    if not tests and not documentation(names) and NO_GPU_TIME.search(body):
        tests = {NONE}
    return tests | engines(names, set())


def add_labels(number: int, labels: set[str]) -> None:
    """Add labels to an issue or pull request."""
    fields = [value for label in sorted(labels) for value in ("-f", f"labels[]={label}")]
    api(f"issues/{number}/labels", "--method", "POST", *fields)


def label_issue(number: int) -> None:
    """Add test and engine labels to an issue that has no test label."""
    issue = api(f"issues/{number}")
    labels = issue_labels(issue["body"] or "")
    if labels and not any(label["name"].startswith("test: ") for label in issue["labels"]):
        add_labels(number, labels)
        print(f"#{number}: added {sorted(labels)}")


def main() -> int:
    """Update the labels of one issue or all open pull requests."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issue", type=int, help="number of the issue to label")
    issue = parser.parse_args().issue
    if issue is not None:
        label_issue(issue)
        return 0
    for pull in [pull for page in pages("pulls?state=open&per_page=100") for pull in page]:
        if pull["user"]["type"] == "Bot":
            continue
        number = pull["number"]
        current = {label["name"] for label in pull["labels"]}
        files = changed_files(number)
        base_sha = pull.get("base", {}).get("sha", "")
        head_sha = pull.get("head", {}).get("sha", "")
        add, remove = label_changes(
            current,
            paths(files),
            runtime_paths(files, base_sha=base_sha, head_sha=head_sha),
        )
        if add:
            add_labels(number, add)
        for label in sorted(remove):
            api(f"issues/{number}/labels/{quote(label)}", "--method", "DELETE")
        if add or remove:
            print(f"#{number}: added {sorted(add)}, removed {sorted(remove)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
