"""Tests for the pull request description check."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tools.maintenance import check_pull_request
from tools.maintenance.check_pull_request import CONFIRMATION, MAX_WORDS, exemption, problems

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
FILES = ["src/narwhal/cli.py", "CHANGELOG.md"]


def found(title: str = "fix: keep requests", body: str = BODY, files: list[str] = FILES) -> str:
    """Return the problems found in a pull request, one per line."""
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


def test_fenced_code_does_not_count_toward_the_length():
    code = "```text\n" + "word " * MAX_WORDS + "\n```"

    assert found(body=BODY.replace("`make check` passed.", code)) == ""


@pytest.mark.parametrize("title", ["feat: add", "perf(router): add", "refactor!: add", "ci!(x): a"])
def test_a_change_users_notice_needs_a_changelog_entry_and_an_issue(title):
    lines = found(title, BODY.replace("Refs #12.", ""), ["src/narwhal/cli.py"])

    assert "CHANGELOG.md" in lines
    assert "#123" in lines


@pytest.mark.parametrize("title", ["docs: add", "refactor(cli): add", "test: add", "ci: add"])
def test_other_changes_need_no_review_context_issue_or_changelog_entry(title):
    body = f"## Change\n\nText.\n\n## Checks\n\nNone.\n\n{BOX}\n"

    assert found(title, body, ["src/narwhal/cli.py"]) == ""


@pytest.mark.parametrize(
    ("kind", "labels", "skipped"),
    [("Bot", [], True), ("User", ["guide-exempt"], True), ("User", ["bug"], False)],
)
def test_bots_and_the_exempt_label_skip_the_check(kind, labels, skipped):
    pull = {"user": {"type": kind}, "labels": [{"name": name} for name in labels]}

    assert (exemption(pull) is not None) is skipped


@pytest.mark.parametrize(("body", "status"), [(BODY, 0), (None, 1)])
def test_main_reads_the_pull_request_and_every_page_of_its_files(
    body, status, argv, monkeypatch, capsys
):
    pull = {"title": "fix: a", "body": body, "user": {"type": "User"}, "labels": []}
    pages = [[{"filename": FILES[0]}], [{"filename": FILES[1]}]]

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        reply = pages if "/files" in command[2] else pull
        return subprocess.CompletedProcess(command, 0, json.dumps(reply))

    monkeypatch.setattr(subprocess, "run", run)
    argv("7")

    assert check_pull_request.main() == status
    assert (check_pull_request.GUIDE in capsys.readouterr().out) is bool(status)
