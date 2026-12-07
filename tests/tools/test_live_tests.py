"""Tests for the live test labels of pull requests and issues."""

from __future__ import annotations

import json
import subprocess

import pytest

from tools.maintenance import live_tests
from tools.maintenance.live_tests import (
    issue_labels,
    label_changes,
    needed,
    passed_on_head,
    paths,
)


@pytest.mark.parametrize(
    ("name", "labels"),
    [
        ("docs/index.md", set()),
        ("tests/dev/test_template.py", set()),
        ("CHANGELOG.md", set()),
        ("src/README.md", set()),
        ("src/narwhal/serving/execution.py", set()),
        ("src/narwhal/observability/journal.py", set()),
        ("src/narwhal/dev/template.py", {"live: single-gpu"}),
        ("src/narwhal/backends/vllm/check.py", {"live: fleet"}),
        ("src/narwhal/new_package/module.py", {"live: fleet"}),
        ("deploy/vllm-gguf/Dockerfile", {"live: fleet"}),
        ("Dockerfile", {"live: fleet"}),
        ("src/narwhal/scheduling/placement.py", {"live: role-switch"}),
        ("src/narwhal/runtime/failover.py", {"live: role-switch"}),
    ],
)
def test_a_changed_path_needs_the_live_test_of_its_package(name, labels):
    assert needed([name]) == labels


def test_a_change_to_several_packages_needs_each_live_test():
    names = ["src/narwhal/dev/template.py", "src/narwhal/backends/vllm/check.py", "CHANGELOG.md"]

    assert needed(names) == {"live: single-gpu", "live: fleet"}


def test_a_file_moved_out_of_a_package_counts_for_that_package():
    moved = {"filename": "tools/a.py", "previous_filename": "src/narwhal/engines/a.py"}

    assert needed(paths([moved])) == {"live: fleet"}


@pytest.mark.parametrize(
    ("current", "name", "add", "remove"),
    [
        pytest.param(set(), "docs/a.md", {"live: none"}, set(), id="no-live-test"),
        pytest.param({"live: none"}, "docs/a.md", set(), set(), id="unchanged"),
        pytest.param(
            {"live: none"},
            "src/narwhal/dev/a.py",
            {"live: single-gpu"},
            {"live: none"},
            id="new-files",
        ),
        pytest.param({"live: benchmark"}, "docs/a.md", set(), set(), id="maintainer-label"),
        pytest.param(
            {"live: none", "live: benchmark"}, "docs/a.md", set(), {"live: none"}, id="conflict"
        ),
        pytest.param({"bug"}, "docs/a.md", {"live: none"}, set(), id="other-label"),
    ],
)
def test_the_labels_follow_the_files_and_keep_a_maintainers_choice(current, name, add, remove):
    assert label_changes(current, [name]) == (add, remove)


def labeled(second: int, name: str = "live: passed") -> dict:
    """Timeline event for a label added at the given second."""
    return {"event": "labeled", "label": {"name": name}, "created_at": at(second)}


def at(second: int) -> str:
    """GitHub timestamp for the given second."""
    return f"2026-01-01T00:00:{second:02}Z"


@pytest.mark.parametrize(
    ("events", "runs", "accepted"),
    [
        pytest.param([labeled(20)], [30, 10], True, id="label-after-push"),
        pytest.param([labeled(20)], [30], False, id="push-after-label"),
        pytest.param([labeled(20), labeled(40)], [30], True, id="label-added-again"),
        pytest.param([labeled(40, "bug")], [10], False, id="another-label"),
        pytest.param([labeled(20)], [], False, id="no-run"),
        pytest.param(
            [labeled(20), {"event": "head_ref_force_pushed", "created_at": at(30)}],
            [10],
            False,
            id="reset-to-an-earlier-commit",
        ),
    ],
)
def test_accepted_results_cover_only_the_commits_before_the_label(
    events, runs, accepted, monkeypatch
):
    replies = {
        "issues/7/timeline": [[{"event": "committed"}], events],
        "actions/runs?head_sha=abc&": [{"workflow_runs": [{"created_at": at(s)} for s in runs]}],
    }
    monkeypatch.setattr(
        live_tests,
        "pages",
        lambda path: next(reply for prefix, reply in replies.items() if path.startswith(prefix)),
    )

    assert passed_on_head(7, "abc") is accepted


def test_main_labels_open_pull_requests_and_skips_bots(argv, monkeypatch):
    pulls = [
        {"number": 7, "user": {"type": "User"}, "labels": [{"name": "live: none"}]},
        {"number": 8, "user": {"type": "Bot"}, "labels": []},
    ]
    writes = []

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        path = command[2].removeprefix(f"repos/{live_tests.REPOSITORY}/")
        if "--method" in command:
            writes.append([path, *command[4:]])
        page = [{"filename": "src/narwhal/dev/template.py"}] if "/files" in path else pulls
        return subprocess.CompletedProcess(command, 0, json.dumps([page]))

    monkeypatch.setattr(subprocess, "run", run)
    argv()

    assert live_tests.main() == 0
    assert writes == [
        ["issues/7/labels", "POST", "-f", "labels[]=live: single-gpu"],
        ["issues/7/labels/live%3A%20none", "DELETE"],
    ]


NO_GPUS = "\r\n\r\n## GPU fleet time\r\n\r\nNone. The task changes no engine.\r\n"


@pytest.mark.parametrize(
    ("body", "labels"),
    [
        pytest.param("Fix it. Package: `src/narwhal/dev/`.", {"live: single-gpu"}, id="one"),
        pytest.param(
            "Packages: `src/narwhal/dev`, `src/narwhal/runtime/` and `src/narwhal/processes.py`.",
            {"live: single-gpu", "live: role-switch", "live: fleet"},
            id="several",
        ),
        pytest.param(
            "Package: `docs/`. See `src/narwhal/dev/`." + NO_GPUS, {"live: none"}, id="none"
        ),
        pytest.param("Package: `src/narwhal/engines/`." + NO_GPUS, {"live: fleet"}, id="strict"),
        pytest.param("Package: `tools/measurement/`.", set(), id="measurement-on-a-fleet"),
        pytest.param("The router stopped." + NO_GPUS, set(), id="no-package"),
    ],
)
def test_an_issue_gets_the_live_tests_of_the_packages_it_names(body, labels):
    assert issue_labels(body) == labels


@pytest.mark.parametrize(
    ("labels", "added"), [(["bug"], ["labels[]=live: single-gpu"]), (["live: waived"], [])]
)
def test_main_labels_an_issue_only_when_it_has_no_live_label(labels, added, argv, monkeypatch):
    issue = {"body": "Package: `src/narwhal/dev/`.", "labels": [{"name": name} for name in labels]}
    writes = []

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if "--method" in command:
            writes.extend(command[6:])
        return subprocess.CompletedProcess(command, 0, json.dumps(issue))

    monkeypatch.setattr(subprocess, "run", run)
    argv("--issue", "7")

    assert live_tests.main() == 0
    assert writes == added
