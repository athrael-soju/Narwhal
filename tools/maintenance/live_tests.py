"""Label issues and pull requests with the live tests they need."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections.abc import Iterable
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote

REPOSITORY = "athrael-soju/Narwhal"
NONE = "live: none"
SINGLE_GPU = "live: single-gpu"
FLEET = "live: fleet"
ROLE_SWITCH = "live: role-switch"
BENCHMARK = "live: benchmark"
PASSED = "live: passed"
WAIVED = "live: waived"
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


def label_changes(current: set[str], names: Iterable[str]) -> tuple[set[str], set[str]]:
    """Missing and outdated live test labels of a pull request."""
    tests = needed(names) | current & TESTS
    wanted = tests or {NONE}
    return wanted - current, (current & {NONE}) - wanted


def passed_on_head(number: int, sha: str) -> bool:
    """Whether a maintainer added `live: passed` after the last push."""
    events = [event for page in pages(f"issues/{number}/timeline?per_page=100") for event in page]
    accepted = max(
        (
            event["created_at"]
            for event in events
            if event.get("event") == "labeled" and event["label"]["name"] == PASSED
        ),
        default="",
    )
    if any(
        event.get("event") == "head_ref_force_pushed" and event["created_at"] >= accepted
        for event in events
    ):
        return False
    # Git lets authors set any commit date, so use the time of the commit's first workflow run.
    runs = [
        run["created_at"]
        for page in pages(f"actions/runs?head_sha={sha}&event=pull_request&per_page=100")
        for run in page["workflow_runs"]
    ]
    return bool(runs) and min(runs) < accepted


def issue_labels(body: str) -> set[str]:
    """Live test labels for the packages listed in an issue."""
    names = [
        name if PurePosixPath(name).suffix else name.rstrip("/") + "/"
        for line in PACKAGES.findall(body)
        for name in re.findall(r"`([^`]+)`", line)
    ]
    tests = needed(names)
    # Benchmark tasks change only files in tools/ but still need a fleet.
    return tests or ({NONE} if names and NO_GPU_TIME.search(body) else set())


def add_labels(number: int, labels: set[str]) -> None:
    """Add labels to an issue or pull request."""
    fields = [value for label in sorted(labels) for value in ("-f", f"labels[]={label}")]
    api(f"issues/{number}/labels", "--method", "POST", *fields)


def label_issue(number: int) -> None:
    """Add live test labels to an issue that has none."""
    issue = api(f"issues/{number}")
    labels = issue_labels(issue["body"] or "")
    if labels and not any(label["name"].startswith("live: ") for label in issue["labels"]):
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
