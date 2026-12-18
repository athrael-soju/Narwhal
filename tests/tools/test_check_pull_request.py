"""Tests for the pull request description check."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tools.maintenance import check_pull_request, live_tests
from tools.maintenance.check_pull_request import (
    CONFIRMATION,
    MAX_WORDS,
    exemption,
    live_problems,
    problems,
)

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = (ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text()
BOX = "- [x] I have read and followed the guides."
BODY = f"""## Change

Queued requests survive a failover. Refs #12.

## Checks

{BOX}

`make check` passed.

## Review context

Stop the primary router under load.
"""
FILES = ["src/narwhal/cli.py", "changelog.d/12.fixed.md"]
RESULTS = "\n## Live test results\n\nThe fleet completed a request on 13b0bbfe.\n"


def found(title: str = "fix: keep requests", body: str = BODY, files: list[str] = FILES) -> str:
    """Problems found in a pull request, one per line."""
    return "\n".join(problems(title, body, files))


def test_a_description_that_follows_the_guide_passes():
    assert found() == ""
    assert found(body=BODY.replace("\n", "\r\n")) == ""


def test_the_unedited_template_fails_for_each_section_and_the_box():
    lines = found(body=TEMPLATE).splitlines()

    assert len(lines) == 5
    for line, expected in zip(
        lines, ["## Change", "## Checks", "## Review context", "tick", "#123"], strict=True
    ):
        assert expected in line


def test_the_box_of_the_template_counts_once_ticked():
    body = BODY.replace(BOX, CONFIRMATION.search(TEMPLATE)[0].replace("[ ]", "[x]"))

    assert found(body=body) == ""


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        pytest.param(("[x]", "[ ]"), "tick", id="unticked-box"),
        pytest.param((BOX, ""), "tick", id="missing-box"),
        pytest.param(("Refs #12.", ""), "#123", id="no-issue"),
        pytest.param(("Refs #12.", "Refs openucx/ucx#12."), "#123", id="issue-elsewhere"),
        pytest.param(("Refs #12.", "Refs #12 in order to"), "in order to", id="filler"),
        pytest.param(("## Checks", "### Outcome\n\n## Checks"), "Outcome", id="heading"),
        pytest.param(("`make check` passed.", ""), "## Checks", id="empty-section"),
        pytest.param(("Queued", "word " * MAX_WORDS), str(MAX_WORDS), id="too-long"),
    ],
)
def test_each_broken_rule_is_reported(change, problem):
    [line] = problems("fix: keep requests", BODY.replace(*change), FILES)

    assert problem in line


def test_fenced_code_is_excluded_from_the_length():
    code = "```text\n" + "word " * MAX_WORDS + "\n```"

    assert found(body=BODY.replace("`make check` passed.", code)) == ""


@pytest.mark.parametrize("title", ["feat: add", "perf(router): add", "refactor!: add", "ci!(x): a"])
def test_a_change_users_notice_needs_a_changelog_fragment_and_an_issue(title):
    lines = found(title, BODY.replace("Refs #12.", ""), ["src/narwhal/cli.py"])

    assert "changelog.d/" in lines
    assert "#123" in lines


def test_ignored_changelog_files_do_not_satisfy_the_fragment_check():
    lines = found(
        "fix: keep requests",
        BODY,
        ["src/narwhal/cli.py", "changelog.d/README.md", "changelog.d/_template.md.jinja"],
    )

    assert "changelog.d/" in lines


@pytest.mark.parametrize("bad", ["changelog.d/12.bugfix.md", "changelog.d/sub/12.fixed.md"])
def test_invalid_changelog_fragment_names_are_reported(bad):
    lines = found("fix: keep requests", BODY, ["src/narwhal/cli.py", bad])

    assert f"Rename {bad}" in lines


@pytest.mark.parametrize(
    ("title", "fragment", "expected"),
    [
        ("fix: drop flag", "changelog.d/12.breaking.md", 'Add "!"'),
        ("feat: drop flag", "changelog.d/12.breaking.md", 'Add "!"'),
        ("fix: add flag", "changelog.d/12.added.md", 'Use a "feat:"'),
    ],
)
def test_fragment_types_must_match_the_pr_title_bump(title, fragment, expected):
    body = (
        BODY
        if title.startswith("fix")
        else BODY.replace("## Review context\n\nStop the primary router under load.\n", "")
    )
    lines = found(title, body, ["src/narwhal/cli.py", fragment])

    assert expected in lines


@pytest.mark.parametrize(
    ("title", "fragment"),
    [
        ("feat!: drop flag", "changelog.d/12.breaking.md"),
        ("fix!: drop flag", "changelog.d/12.breaking.md"),
        ("feat: add flag", "changelog.d/12.added.md"),
        ("docs: add highlights", "changelog.d/01-vllm.highlight.md"),
    ],
)
def test_matching_fragment_types_and_pr_titles_pass(title, fragment):
    assert found(title, BODY, ["src/narwhal/cli.py", fragment]) == ""


@pytest.mark.parametrize("title", ["docs: add", "refactor(cli): add", "test: add", "ci: add"])
def test_other_changes_need_no_review_context_issue_or_changelog_entry(title):
    body = f"## Change\n\nText.\n\n## Checks\n\nNone.\n\n{BOX}\n"

    assert found(title, body, ["src/narwhal/cli.py"]) == ""


@pytest.mark.parametrize(
    ("kind", "labels", "merged", "skipped"),
    [
        ("Bot", [], False, True),
        ("User", ["guide-exempt"], False, True),
        ("User", ["bug"], True, True),
        ("User", ["bug"], False, False),
    ],
)
def test_merged_pulls_bots_and_the_exempt_label_skip_the_check(kind, labels, merged, skipped):
    pull = {
        "user": {"type": kind},
        "labels": [{"name": name} for name in labels],
        "merged": merged,
    }

    assert (exemption(pull) is not None) is skipped


@pytest.mark.parametrize(
    ("body", "acceptance", "expected"),
    [
        pytest.param(
            BODY, "accepted", ("## Live test results", "test: GPU test waived"), id="no-section"
        ),
        pytest.param(
            TEMPLATE,
            "accepted",
            ("## Live test results", "test: GPU test waived"),
            id="unedited-template",
        ),
        pytest.param(
            BODY + RESULTS.replace("13b0bbfe", "main"),
            "accepted",
            ("## Live test results",),
            id="no-commit",
        ),
        pytest.param(
            BODY + RESULTS,
            "missing",
            ("test: GPU results accepted", "is missing", "test: GPU test waived"),
            id="missing-label",
        ),
        pytest.param(
            BODY + RESULTS,
            "outdated",
            ("before the latest commit (deadbeef1)", "remove and re-add"),
            id="outdated-label",
        ),
        pytest.param(
            BODY + RESULTS,
            "force_pushed",
            ("before the latest force-push (deadbeef1)", "remove and re-add"),
            id="force-pushed",
        ),
        pytest.param(
            BODY + RESULTS,
            "no_run",
            ("no `pull_request` workflow run", "deadbeef1"),
            id="no-run",
        ),
    ],
)
def test_a_live_test_needs_results_and_a_maintainers_label(body, acceptance, expected):
    [line] = live_problems(
        body, {"test: deploy and split requests"}, acceptance, head_sha="deadbeef1234"
    )

    for text in expected:
        assert text in line
    assert "test: deploy and split requests" in line


def test_accepted_results_and_changes_without_a_live_test_pass():
    assert not list(live_problems(BODY + RESULTS, {"test: deploy and split requests"}, "accepted"))
    assert not list(live_problems(BODY, set(), "missing"))


@pytest.mark.parametrize(
    ("body", "labels", "acceptance", "status"),
    [
        pytest.param(BODY + RESULTS, ["test: GPU results accepted"], "accepted", 0, id="accepted"),
        pytest.param(BODY + RESULTS, ["test: GPU results accepted"], "outdated", 1, id="outdated"),
        pytest.param(BODY + RESULTS, [], "accepted", 1, id="not-accepted"),
        pytest.param(BODY, ["test: CPU only"], "missing", 1, id="none-does-not-waive"),
        pytest.param(BODY, ["test: GPU test waived"], "missing", 0, id="waived"),
        pytest.param(None, ["test: GPU test waived"], "missing", 1, id="no-description"),
    ],
)
def test_main_reads_the_pull_request_its_labels_and_every_page_of_its_files(
    body, labels, acceptance, status, argv, monkeypatch, capsys
):
    pull = {
        "title": "fix: a",
        "body": body,
        "user": {"type": "User"},
        "labels": [{"name": name} for name in labels],
        "head": {"sha": "abc1234567"},
    }
    pages = [[{"filename": FILES[0]}], [{"filename": FILES[1]}]]

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        reply = pages if "/files" in command[2] else pull
        return subprocess.CompletedProcess(command, 0, json.dumps(reply))

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(live_tests, "acceptance_status", lambda number, sha: acceptance)
    argv("7")

    assert check_pull_request.main() == status
    assert (check_pull_request.GUIDE in capsys.readouterr().out) is bool(status)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(BODY.replace("[x]", "[ ]"), id="unticked-box"),
        pytest.param(BODY.replace(BOX, ""), id="missing-box"),
    ],
)
def test_confirmation_can_be_skipped_while_other_rules_still_apply(body):
    assert not list(problems("fix: keep requests", body, FILES, require_confirmation=False))
    [line] = problems(
        "fix: keep requests",
        body.replace("`make check` passed.", ""),
        FILES,
        require_confirmation=False,
    )

    assert "## Checks" in line


@pytest.mark.parametrize(
    ("association", "status"),
    [
        ("OWNER", 0),
        ("MEMBER", 0),
        ("COLLABORATOR", 0),
        ("CONTRIBUTOR", 1),
        ("FIRST_TIME_CONTRIBUTOR", 1),
        ("NONE", 1),
    ],
)
def test_maintainers_skip_only_the_confirmation_box(association, status, argv, monkeypatch, capsys):
    pull = {
        "title": "docs: clarify check",
        "body": "## Change\n\nText.\n\n## Checks\n\n"
        "- [ ] I have read and followed the guides.\n\n`make check` passed.\n",
        "user": {"type": "User"},
        "author_association": association,
        "labels": [],
        "head": {"sha": "abc1234567"},
    }
    pages = [[{"filename": "AGENTS.md"}]]

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        reply = pages if "/files" in command[2] else pull
        return subprocess.CompletedProcess(command, 0, json.dumps(reply))

    monkeypatch.setattr(subprocess, "run", run)
    argv("7")

    assert check_pull_request.main() == status
    output = capsys.readouterr().out
    assert ("tick" in output) is bool(status)


def test_help_string_only_changes_in_src_pass_without_live_tests(argv, monkeypatch):
    pull = {
        "title": "docs: simplify CLI help",
        "body": "## Change\n\nShortens help text.\n\n## Checks\n\n`make docs-lint` passed.\n",
        "user": {"type": "User"},
        "author_association": "OWNER",
        "labels": [],
        "base": {"sha": "base123"},
        "head": {"sha": "head123", "ref": "docs/help"},
    }
    pages = [[{"filename": "src/narwhal/deployment/cli.py", "status": "modified"}]]

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        reply = pages if "/files" in command[2] else pull
        return subprocess.CompletedProcess(command, 0, json.dumps(reply))

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        live_tests,
        "file_source",
        lambda path, ref: f'ap.add_argument("--x", help="{ref}")\n',
    )
    argv("7")

    assert check_pull_request.main() == 0
