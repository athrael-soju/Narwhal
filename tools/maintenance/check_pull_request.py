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

from tools.maintenance import check_docs, live_tests, release
from tools.maintenance.live_tests import REPOSITORY, api

GUIDE = f"https://github.com/{REPOSITORY}/blob/main/CONTRIBUTING.md#pull-requests"
LIVE_TESTS = f"https://github.com/{REPOSITORY}/blob/main/DEVELOPMENT.md#live-tests"
ACCEPT_LIVE_TESTS = (
    f"https://github.com/{REPOSITORY}/blob/main/DEVELOPMENT.md#accept-live-test-results"
)
EXEMPT = "guide-exempt"
MAINTAINERS = {"OWNER", "MEMBER", "COLLABORATOR"}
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
    """Description without the instructions from the template."""
    text = CONFIRMATION.sub("", COMMENT.sub("", body.replace("\r\n", "\n")))
    instructions = {line for line in TEMPLATE.read_text().splitlines() if line[:1] not in ("", "#")}
    return "\n".join(line for line in text.splitlines() if line.rstrip() not in instructions)


def description(text: str) -> check_docs.Page:
    """Pull request description as a documentation page."""
    return check_docs.Page(check_docs.ROOT / "description", "", text, 0)


def problems(
    title: str, body: str, files: Iterable[str], *, require_confirmation: bool = True
) -> Iterator[str]:
    """Messages for the contributing guide rules that a pull request breaks."""
    match = TITLE.match(title)
    kind = match[1] if match else ""
    breaking_title = bool(match and (match[2] or match[3]))
    user_facing = kind in USER_FACING or breaking_title
    confirmation = CONFIRMATION.search(COMMENT.sub("", body.replace("\r\n", "\n")))
    text = written(body)
    page = description(text)
    found = sections(page)

    for name in ("Change", "Checks", *(["Review context"] if kind == "fix" else [])):
        if not found.get(name.lower()):
            yield f'Fill in the "## {name}" section of the pull request template.'
    if require_confirmation and (confirmation is None or confirmation[1] == " "):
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
    prefix = f"{release.FRAGMENTS_DIR}/"
    allowed = ", ".join(sorted(release.FRAGMENT_TYPES))
    fragment_kinds: set[str] = set()
    for name in sorted(names):
        if not name.startswith(prefix):
            continue
        rel = name.removeprefix(prefix)
        if rel in release.FRAGMENT_IGNORE:
            continue
        fragment_kind = None if "/" in rel else release.fragment_type(rel)
        if fragment_kind is None:
            yield (f"Rename {name} to {prefix}<issue-or-slug>.<type>.md with type in: {allowed}.")
        else:
            fragment_kinds.add(fragment_kind)
    if user_facing and any(name.startswith("src/") for name in names) and not fragment_kinds:
        yield (
            f"Add a release note fragment under {prefix} "
            f"(for example, {prefix}<issue>.fixed.md). See {prefix}README.md."
        )
    if "breaking" in fragment_kinds and not breaking_title:
        yield (
            'Add "!" to the PR title (for example, "feat!:" or "fix!:") '
            "because this PR adds a .breaking.md fragment."
        )
    elif "added" in fragment_kinds and kind != "feat" and not breaking_title:
        yield 'Use a "feat:" PR title because this PR adds an .added.md fragment.'


def live_problems(
    body: str, tests: set[str], acceptance: str, *, head_sha: str = ""
) -> Iterator[str]:
    """Messages for live test results that are missing or not yet accepted."""
    if not tests:
        return
    names = ", ".join(f"`{name}`" for name in sorted(tests))
    results = sections(description(written(body))).get("live test results", "")
    if not COMMIT.search(results):
        yield (
            f"This PR requires live GPU tests ({names}). Add the test results and tested commit "
            f'SHA to the "## Live test results" section, or have a maintainer add '
            f"`{live_tests.WAIVED}`. See {LIVE_TESTS}"
        )
        return
    commit = f" ({head_sha[:9]})" if head_sha else ""
    if acceptance == "missing":
        yield (
            f"This PR requires live GPU tests ({names}), but the `{live_tests.PASSED}` label is "
            f"missing. Add `{live_tests.PASSED}` once the description lists passing results and "
            f"the tested commit SHA (or have a maintainer add `{live_tests.WAIVED}`). "
            f"See {ACCEPT_LIVE_TESTS}"
        )
    elif acceptance == "outdated":
        yield (
            f"`{live_tests.PASSED}` was added before the latest commit{commit} for {names}. "
            f"To approve the current head commit, remove and re-add `{live_tests.PASSED}`. "
            f"See {ACCEPT_LIVE_TESTS}"
        )
    elif acceptance == "force_pushed":
        yield (
            f"`{live_tests.PASSED}` was added before the latest force-push{commit} for {names}. "
            f"To approve the current head commit, remove and re-add `{live_tests.PASSED}`. "
            f"See {ACCEPT_LIVE_TESTS}"
        )
    elif acceptance == "no_run":
        yield (
            f"Cannot verify `{live_tests.PASSED}` for {names} because no `pull_request` workflow "
            f"run was found for the current head commit{commit}. Wait for CI to start on the "
            f"head commit, then remove and re-add `{live_tests.PASSED}`. See {ACCEPT_LIVE_TESTS}"
        )
    elif acceptance != "accepted":
        yield (
            f"The live test results for {names} require the `{live_tests.PASSED}` label. "
            f"See {ACCEPT_LIVE_TESTS}"
        )


def exemption(pull: dict[str, Any]) -> str | None:
    """Reason to skip a pull request, or None to check it."""
    if pull.get("merged"):
        return "it is already merged"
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
    require_confirmation = pull.get("author_association") not in MAINTAINERS
    found = list(
        problems(
            pull["title"],
            body,
            [file["filename"] for file in files],
            require_confirmation=require_confirmation,
        )
    )
    labels = {label["name"] for label in pull["labels"]}
    if live_tests.WAIVED not in labels:
        base_sha = pull.get("base", {}).get("sha", "")
        head_sha = pull.get("head", {}).get("sha", "")
        active = live_tests.runtime_paths(files, base_sha=base_sha, head_sha=head_sha)
        tests = live_tests.needed(active) | labels & live_tests.TESTS
        if tests:
            head_branch = pull.get("head", {}).get("ref", "")
            acceptance = (
                (
                    live_tests.acceptance_status(
                        number,
                        head_sha,
                        head_branch=head_branch,
                        base_sha=base_sha,
                        pr_paths=live_tests.paths(files),
                    )
                    if head_branch
                    else live_tests.acceptance_status(number, head_sha)
                )
                if live_tests.PASSED in labels
                else "missing"
            )
            found += live_problems(body, tests, acceptance, head_sha=head_sha)
    for line in found:
        print(f"- {line}")
    if found:
        print(f"Update #{number} to follow the contributing guide: {GUIDE}")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
