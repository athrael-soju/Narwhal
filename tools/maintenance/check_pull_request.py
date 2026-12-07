"""Check a pull request's description and changelog entry against CONTRIBUTING.md."""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.maintenance import check_docs, live_tests
from tools.maintenance.live_tests import REPOSITORY, api

GUIDE = f"https://github.com/{REPOSITORY}/blob/main/CONTRIBUTING.md#pull-requests"
LIVE_TESTS = f"https://github.com/{REPOSITORY}/blob/main/DEVELOPMENT.md#live-tests"
EXEMPT = "guide-exempt"
MAX_WORDS = 400
# Title types for changes that affect Narwhal users.
USER_FACING = {"feat", "fix", "perf"}
TEMPLATE = check_docs.ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md"

TITLE = re.compile(r"(\w+)(!?)(?:\([^)]*\))?(!?):")
COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
CONFIRMATION = re.compile(r"^\s*[-*] \[([ xX])\] I have read and followed the .*$", re.M)
COMMIT = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b")
ISSUE = re.compile(rf"(?<![\w/&#.-])#\d+\b|github\.com/{REPOSITORY}/issues/\d+", re.I)


def sections(page: check_docs.Page) -> dict[str, str]:
    """Text below each level 2 heading, by heading in lower case."""
    found: dict[str, list[str]] = {}
    current: list[str] = []
    headings = {
        number for number, line in check_docs.prose_lines(page.body) if line.startswith("## ")
    }
    for number, line in enumerate(page.body.splitlines(), 1):
        if number in headings:
            current = found.setdefault(line[3:].strip().lower(), [])
        else:
            current.append(line)
    return {name: "\n".join(lines).strip() for name, lines in found.items()}


def written(body: str) -> str:
    """Text that the author added to the pull request template."""
    text = CONFIRMATION.sub("", COMMENT.sub("", body.replace("\r\n", "\n")))
    instructions = {line for line in TEMPLATE.read_text().splitlines() if line[:1] not in ("", "#")}
    return "\n".join(line for line in text.splitlines() if line.rstrip() not in instructions)


def description(text: str) -> check_docs.Page:
    """Page that holds the text of a description."""
    return check_docs.Page(check_docs.ROOT / "description", "", text, 0)


def problems(title: str, body: str, files: Iterable[str]) -> Iterator[str]:
    """Messages for the contributing guide rules that a pull request breaks."""
    match = TITLE.match(title)
    kind = match[1] if match else ""
    user_facing = kind in USER_FACING or bool(match and (match[2] or match[3]))
    confirmation = CONFIRMATION.search(COMMENT.sub("", body.replace("\r\n", "\n")))
    text = written(body)
    page = description(text)
    found = sections(page)

    for name in ("Change", "Checks", *(["Review context"] if kind == "fix" else [])):
        if not found.get(name.lower()):
            yield f'Fill in the "## {name}" section of the pull request template.'
    if confirmation is None or confirmation[1] == " ":
        yield "Read both guides, then tick the box to confirm that you followed them."
    lines = [line for _, line in check_docs.prose_lines(text)]
    prose = check_docs.CODE_SPAN.sub(" ", "\n".join(lines))
    if user_facing and not ISSUE.search(prose):
        yield "Link to the Narwhal issue for this change, such as #123."
    count = check_docs.words(page)
    if count > MAX_WORDS:
        yield f"Shorten the description from {count} to {MAX_WORDS} words, excluding fenced code."
    for phrase in check_docs.FILLER.finditer(prose):
        yield f"Remove the filler phrase {' '.join(phrase[0].split())!r}."
    for line in lines:
        heading = check_docs.HEADING.match(line)
        if heading and check_docs.normalize(heading[1]) in check_docs.GENERIC_HEADINGS:
            yield f"Replace the generic heading {heading[1]!r}."
    names = set(files)
    if (
        user_facing
        and any(name.startswith("src/") for name in names)
        and "CHANGELOG.md" not in names
    ):
        yield 'Describe the change under "## [Unreleased]" in CHANGELOG.md.'


def live_problems(body: str, tests: set[str], passed: bool) -> Iterator[str]:
    """Messages for the live test results that a pull request still needs."""
    if not tests:
        return
    names = ", ".join(f"`{name}`" for name in sorted(tests))
    results = sections(description(written(body))).get("live test results", "")
    if not COMMIT.search(results):
        yield (
            f"This change needs a live test for each of these labels: {names}. Add the results "
            f'and the commit you tested to the "## Live test results" section. See {LIVE_TESTS}'
        )
    elif not passed:
        yield (
            f"A maintainer must read the live test results for {names} and add the "
            f"`{live_tests.PASSED}` label. You do not need to do anything."
        )


def exemption(pull: dict[str, Any]) -> str | None:
    """Reason to skip a pull request, or None to check it."""
    if pull["user"]["type"] == "Bot":
        return "a bot opened it"
    if EXEMPT in {label["name"] for label in pull["labels"]}:
        return f"it has the {EXEMPT} label"
    return None


def main() -> int:
    """Print each rule that the pull request breaks and return 1 if there are any."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("number", type=int, help="pull request number")
    number = parser.parse_args().number
    pull = api(f"pulls/{number}")
    reason = exemption(pull)
    if reason:
        print(f"Skipped #{number}: {reason}.")
        return 0
    body = pull["body"] or ""
    files = live_tests.changed_files(number)
    found = list(problems(pull["title"], body, [file["filename"] for file in files]))
    labels = {label["name"] for label in pull["labels"]}
    if live_tests.WAIVED not in labels:
        tests = live_tests.needed(live_tests.paths(files)) | labels & live_tests.TESTS
        passed = live_tests.PASSED in labels and live_tests.passed_on_head(
            number, pull["head"]["sha"]
        )
        found += live_problems(body, tests, passed)
    for line in found:
        print(f"- {line}")
    if found:
        print(f"Update #{number} to follow the contributing guide: {GUIDE}")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
