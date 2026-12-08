"""Label issues and pull requests with the live tests and engines they need."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections.abc import Collection, Iterable
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote

REPOSITORY = "athrael-soju/Narwhal"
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


def label_changes(current: set[str], names: Collection[str]) -> tuple[set[str], set[str]]:
    """Missing and outdated test and engine labels of a pull request."""
    if WAIVED in current:
        return set(), set()
    tests = needed(names) | current & TESTS
    if not tests and not documentation(names):
        tests = {NONE}
    wanted = tests | engines(names, current)
    return wanted - current, current & {NONE, *FLEET_ENGINES} - wanted


def acceptance_status(number: int, sha: str) -> str:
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
        return "outdated"
    return "accepted"


def passed_on_head(number: int, sha: str) -> bool:
    """Whether a maintainer accepted the live test results after the last push."""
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
        add, remove = label_changes(current, paths(changed_files(number)))
        if add:
            add_labels(number, add)
        for label in sorted(remove):
            api(f"issues/{number}/labels/{quote(label)}", "--method", "DELETE")
        if add or remove:
            print(f"#{number}: added {sorted(add)}, removed {sorted(remove)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
