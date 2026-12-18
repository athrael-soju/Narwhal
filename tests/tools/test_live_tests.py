"""Tests for the live test labels of pull requests and issues."""

from __future__ import annotations

import base64
import json
import subprocess

import pytest

from tools.maintenance import live_tests
from tools.maintenance.live_tests import (
    acceptance_status,
    issue_labels,
    label_changes,
    needed,
    passed_on_head,
    paths,
    runtime_paths,
    same_runtime_ast,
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
        ("src/narwhal/dev/template.py", {"test: local fleet on 1 GPU"}),
        ("src/narwhal/backends/vllm/check.py", {"test: deploy and split requests"}),
        ("src/narwhal/new_package/module.py", {"test: deploy and split requests"}),
        ("deploy/vllm-gguf/Dockerfile", {"test: deploy and split requests"}),
        ("Dockerfile", {"test: deploy and split requests"}),
        ("src/narwhal/scheduling/placement.py", {"test: role switch under load"}),
        ("src/narwhal/runtime/failover.py", {"test: role switch under load"}),
    ],
)
def test_a_changed_path_needs_the_live_test_of_its_package(name, labels):
    assert needed([name]) == labels


def test_a_change_to_several_packages_needs_each_live_test():
    names = ["src/narwhal/dev/template.py", "src/narwhal/backends/vllm/check.py", "CHANGELOG.md"]

    assert needed(names) == {"test: local fleet on 1 GPU", "test: deploy and split requests"}


def test_a_file_moved_out_of_a_package_counts_for_that_package():
    moved = {"filename": "tools/a.py", "previous_filename": "src/narwhal/engines/a.py"}

    assert needed(paths([moved])) == {"test: deploy and split requests"}


@pytest.mark.parametrize(
    ("current", "name", "add", "remove"),
    [
        pytest.param(set(), "tools/a.py", {"test: CPU only"}, set(), id="no-live-test"),
        pytest.param({"test: CPU only"}, "tools/a.py", set(), set(), id="unchanged"),
        pytest.param(
            {"test: CPU only"},
            "src/narwhal/dev/a.py",
            {"test: local fleet on 1 GPU"},
            {"test: CPU only"},
            id="new-files",
        ),
        pytest.param(
            {"test: benchmark before and after"}, "tools/a.py", set(), set(), id="maintainer-label"
        ),
        pytest.param(
            {"test: CPU only", "test: benchmark before and after"},
            "tools/a.py",
            set(),
            {"test: CPU only"},
            id="conflict",
        ),
        pytest.param({"bug"}, "tools/a.py", {"test: CPU only"}, set(), id="other-label"),
        pytest.param(set(), "src/README.md", set(), set(), id="documentation"),
        pytest.param({"test: CPU only"}, "docs/a.png", set(), {"test: CPU only"}, id="image"),
        pytest.param({"test: GPU test waived"}, "src/narwhal/dev/a.py", set(), set(), id="waived"),
    ],
)
def test_the_labels_follow_the_files_and_keep_a_maintainers_choice(current, name, add, remove):
    assert label_changes(current, [name]) == (add, remove)


@pytest.mark.parametrize(
    ("current", "folders", "add", "remove"),
    [
        pytest.param(set(), ["sglang"], {"SGLang"}, set(), id="one"),
        pytest.param({"vLLM"}, ["llamacpp"], {"llama.cpp"}, set(), id="maintainer-label"),
        pytest.param({"vLLM"}, ["sglang", "trtllm"], {"all engines"}, {"vLLM"}, id="all"),
        pytest.param({"all engines"}, ["vllm"], set(), set(), id="already-all"),
    ],
)
def test_a_change_to_a_backend_gets_its_engine_label(current, folders, add, remove):
    names = [f"src/narwhal/backends/{folder}/runtime.py" for folder in folders]

    assert label_changes(current | {"test: deploy and split requests"}, names) == (add, remove)


def labeled(second: int, name: str = "test: GPU results accepted") -> dict:
    """Timeline event for a label added at the given second."""
    return {"event": "labeled", "label": {"name": name}, "created_at": at(second)}


def at(second: int) -> str:
    """GitHub timestamp for the given second."""
    return f"2026-01-01T00:00:{second:02}Z"


@pytest.mark.parametrize(
    ("events", "runs", "expected_status", "accepted"),
    [
        pytest.param([labeled(20)], [30, 10], "accepted", True, id="label-after-push"),
        pytest.param([labeled(20)], [30], "outdated", False, id="push-after-label"),
        pytest.param([labeled(20), labeled(40)], [30], "accepted", True, id="label-added-again"),
        pytest.param([labeled(40, "bug")], [10], "missing", False, id="another-label"),
        pytest.param([labeled(20)], [], "no_run", False, id="no-run"),
        pytest.param(
            [labeled(20), {"event": "head_ref_force_pushed", "created_at": at(30)}],
            [10],
            "force_pushed",
            False,
            id="reset-to-an-earlier-commit",
        ),
    ],
)
def test_accepted_results_cover_only_the_commits_before_the_label(
    events, runs, expected_status, accepted, monkeypatch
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

    assert acceptance_status(7, "abc") == expected_status
    assert passed_on_head(7, "abc") is accepted


def test_main_labels_open_pull_requests_and_skips_bots(argv, monkeypatch):
    pulls = [
        {"number": 7, "user": {"type": "User"}, "labels": [{"name": "test: CPU only"}]},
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
        ["issues/7/labels", "POST", "-f", "labels[]=test: local fleet on 1 GPU"],
        ["issues/7/labels/test%3A%20CPU%20only", "DELETE"],
    ]


NO_GPUS = "\r\n\r\n## GPU fleet time\r\n\r\nNone. The task changes no engine.\r\n"


@pytest.mark.parametrize(
    ("body", "labels"),
    [
        pytest.param(
            "Fix it. Package: `src/narwhal/dev/`.", {"test: local fleet on 1 GPU"}, id="one"
        ),
        pytest.param(
            "Packages: `src/narwhal/dev`, `src/narwhal/runtime/` and `src/narwhal/processes.py`.",
            {
                "test: local fleet on 1 GPU",
                "test: role switch under load",
                "test: deploy and split requests",
            },
            id="several",
        ),
        pytest.param(
            "Package: `tools/`. See `src/narwhal/dev/`." + NO_GPUS, {"test: CPU only"}, id="none"
        ),
        pytest.param(
            "Package: `src/narwhal/engines/`." + NO_GPUS,
            {"test: deploy and split requests"},
            id="strict",
        ),
        pytest.param(
            "Package: `src/narwhal/backends/vllm/`.",
            {"test: deploy and split requests", "vLLM"},
            id="backend",
        ),
        pytest.param("Package: `docs/`." + NO_GPUS, set(), id="documentation"),
        pytest.param("Package: `tools/measurement/`.", set(), id="measurement-on-a-fleet"),
        pytest.param("The router stopped." + NO_GPUS, set(), id="no-package"),
    ],
)
def test_an_issue_gets_the_labels_of_the_packages_it_names(body, labels):
    assert issue_labels(body) == labels


@pytest.mark.parametrize(
    ("labels", "added"),
    [(["bug"], ["labels[]=test: local fleet on 1 GPU"]), (["test: GPU test waived"], [])],
)
def test_main_labels_an_issue_only_when_it_has_no_test_label(labels, added, argv, monkeypatch):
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


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param("x = 1\n", "# note\nx = 1\n", id="comment"),
        pytest.param(
            "def f():\n    return 1\n",
            'def f():\n    """Doc."""\n    return 1\n',
            id="added-docstring",
        ),
        pytest.param(
            'class C:\n    """Old."""\n', "class C:\n    pass\n", id="class-docstring-to-pass"
        ),
        pytest.param('X = 1\n"""Old."""\n', 'X = 1\n"""New."""\n', id="attribute-docstring"),
        pytest.param(
            'x: int = Field(default=1, description="old")\n',
            'x: int = Field(default=1, description="new")\n',
            id="pydantic-field-description",
        ),
        pytest.param(
            'ap.add_argument("--n", default=1, help="old")\n',
            'ap.add_argument("--n", default=1, help="new " "text")\n',
            id="argparse-help",
        ),
        pytest.param(
            'ap.add_argument("--n", default=1, help=f"old {cfg.LIMIT}")\n',
            'ap.add_argument("--n", default=1, help=f"new {cfg.LIMIT} text")\n',
            id="argparse-fstring-help",
        ),
        pytest.param(
            'ArgumentParser(description=__doc__, epilog="a")\n',
            'ArgumentParser(description="custom", epilog="b")\n',
            id="argument-parser-description",
        ),
    ],
)
def test_docstrings_comments_and_help_text_preserve_the_runtime_ast(before, after):
    assert same_runtime_ast(before, after)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param("x = 1\n", "x = 2\n", id="value"),
        pytest.param(
            'ap.add_argument("--a", help="x")\n', 'ap.add_argument("--b", help="x")\n', id="flag"
        ),
        pytest.param(
            'ap.add_argument("--a", help="x")\n',
            'ap.add_argument("--a", help="==SUPPRESS==")\n',
            id="suppress",
        ),
        pytest.param('job(description="a")\n', 'job(description="b")\n', id="non-doc-call"),
        pytest.param(
            'Field(default="a", description="x")\n',
            'Field(default="b", description="x")\n',
            id="field-default",
        ),
        pytest.param('raise ValueError("a")\n', 'raise ValueError("b")\n', id="error-message"),
        pytest.param(
            "def f(x: int) -> int:\n    return x\n",
            "def f(x: str) -> int:\n    return x\n",
            id="annotation",
        ),
        pytest.param(
            'ap.add_argument("--a", help=f"{side_effect()}")\n',
            'ap.add_argument("--a", help="plain")\n',
            id="impure-fstring-call",
        ),
        pytest.param("def f(:\n", "def f(:\n", id="syntax-error"),
    ],
)
def test_any_executable_or_signature_change_alters_the_runtime_ast(before, after):
    assert not same_runtime_ast(before, after)


def encoded(source: str) -> dict[str, str]:
    """GitHub contents API payload for a UTF-8 file."""
    return {"encoding": "base64", "content": base64.b64encode(source.encode()).decode()}


def test_file_source_decodes_base64_contents_from_github(monkeypatch):
    monkeypatch.setattr(live_tests, "api", lambda path, *_: encoded("x = 1\n"))

    assert live_tests.file_source("src/narwhal/cli.py", "abc123") == "x = 1\n"


def test_doc_only_edits_in_src_produce_cpu_only_labels(monkeypatch):
    sources = {
        ("src/narwhal/scheduling/opening.py", "base"): "def f():\n    return 1\n",
        ("src/narwhal/scheduling/opening.py", "head"): "def f():\n    # comment\n    return 1\n",
        ("src/narwhal/backends/sglang/plan.py", "base"): '"""Old."""\nx = 1\n',
        ("src/narwhal/backends/sglang/plan.py", "head"): '"""New."""\nx = 1\n',
    }
    files = [
        {"filename": "src/narwhal/scheduling/opening.py", "status": "modified"},
        {"filename": "src/narwhal/backends/sglang/plan.py", "status": "modified"},
        {"filename": "docs/concepts/role-control.md", "status": "modified"},
    ]
    monkeypatch.setattr(live_tests, "file_source", lambda path, ref: sources.get((path, ref)))

    active = runtime_paths(files, base_sha="base", head_sha="head")

    assert active == {"docs/concepts/role-control.md"}
    assert label_changes(set(), paths(files), active) == ({"test: CPU only"}, set())


def test_post_acceptance_prose_and_docstring_commits_keep_accepted_status(monkeypatch):
    replies = {
        "issues/7/timeline": [[labeled(20)]],
        "actions/runs?head_sha=head2&": [{"workflow_runs": [{"created_at": at(30)}]}],
        "actions/runs?branch=batch-1&": [
            {
                "workflow_runs": [
                    {"created_at": at(10), "head_sha": "head1", "pull_requests": [{"number": 7}]},
                    {"created_at": at(30), "head_sha": "head2", "pull_requests": [{"number": 7}]},
                ]
            }
        ],
    }
    comparison = {
        "status": "ahead",
        "files": [
            {"filename": "docs/concepts/role-control.md", "status": "modified"},
            {"filename": "changelog.d/1130.fixed.md", "status": "modified"},
            {"filename": "src/narwhal/scheduling/opening.py", "status": "modified"},
        ],
    }
    monkeypatch.setattr(
        live_tests,
        "pages",
        lambda path: next(reply for prefix, reply in replies.items() if path.startswith(prefix)),
    )
    monkeypatch.setattr(live_tests, "api", lambda path, *_: comparison)
    monkeypatch.setattr(live_tests, "file_source", lambda path, ref: f"# {ref}\nx = 1\n")

    assert acceptance_status(7, "head2", head_branch="batch-1") == "accepted"

    monkeypatch.setattr(
        live_tests,
        "file_source",
        lambda path, ref: "x = 1\n" if ref == "head1" else "x = 2\n",
    )
    assert acceptance_status(7, "head2", head_branch="batch-1") == "outdated"


def test_merging_base_branch_changes_preserves_accepted_status(monkeypatch):
    replies = {
        "issues/7/timeline": [[labeled(20)]],
        "actions/runs?head_sha=head2&": [{"workflow_runs": [{"created_at": at(30)}]}],
        "actions/runs?branch=integration&": [
            {
                "workflow_runs": [
                    {"created_at": at(10), "head_sha": "head1", "pull_requests": [{"number": 7}]},
                    {"created_at": at(30), "head_sha": "head2", "pull_requests": [{"number": 7}]},
                ]
            }
        ],
    }
    comparisons = {
        "compare/head1...head2": {
            "status": "ahead",
            "files": [
                {"filename": "deploy/helm/narwhal/Chart.yaml", "status": "modified"},
                {"filename": "pyproject.toml", "status": "modified"},
                {"filename": "DEVELOPMENT.md", "status": "modified"},
                {"filename": "tools/measurement/router_benchmark/cli.py", "status": "modified"},
            ],
        },
        "compare/head1...base2": {
            "files": [
                {"filename": "deploy/helm/narwhal/Chart.yaml", "status": "modified"},
                {"filename": "pyproject.toml", "status": "modified"},
            ]
        },
    }
    monkeypatch.setattr(
        live_tests,
        "pages",
        lambda path: next(reply for prefix, reply in replies.items() if path.startswith(prefix)),
    )
    monkeypatch.setattr(live_tests, "api", lambda path, *_: comparisons[path])
    monkeypatch.setattr(live_tests, "file_source", lambda path, ref: f"# {ref}\nx = 1\n")
    pr_paths = {
        "src/narwhal/scheduling/reactive.py",
        "DEVELOPMENT.md",
        "tools/measurement/router_benchmark/cli.py",
    }

    assert (
        acceptance_status(
            7, "head2", head_branch="integration", base_sha="base2", pr_paths=pr_paths
        )
        == "accepted"
    )
    assert (
        acceptance_status(
            7,
            "head2",
            head_branch="integration",
            base_sha="base2",
            pr_paths=pr_paths | {"deploy/helm/narwhal/Chart.yaml"},
        )
        == "outdated"
    )
