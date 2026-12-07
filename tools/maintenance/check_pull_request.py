"""Check a pull request's description and changelog entry against CONTRIBUTING.md."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.maintenance import check_docs

REPOSITORY = "athrael-soju/Narwhal"
GUIDE = f"https://github.com/{REPOSITORY}/blob/main/CONTRIBUTING.md#pull-requests"
EXEMPT = "guide-exempt"
MAX_WORDS = 400
# Title types for changes that affect Narwhal users.
USER_FACING = {"feat", "fix", "perf"}
TEMPLATE = check_docs.ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md"

TITLE = re.compile(r"(\w+)(!?)(?:\([^)]*\))?(!?):")
COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
CONFIRMATION = re.compile(r"^\s*[-*] \[([ xX])\] I have read and followed the .*$", re.M)
ISSUE = re.compile(rf"(?<![\w/&#.-])#\d+\b|github\.com/{REPOSITORY}/issues/\d+", re.I)


def sections(page: check_docs.Page) -> dict[str, str]:
    """Map each level 2 heading, in lower case, to the text below it."""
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


def problems(title: str, body: str, files: Iterable[str]) -> Iterator[str]:
    """Yield a message for each contributing guide rule that a pull request breaks."""
    match = TITLE.match(title)
    kind = match[1] if match else ""
    user_facing = kind in USER_FACING or bool(match and (match[2] or match[3]))
    text = COMMENT.sub("", body.replace("\r\n", "\n"))
    confirmation = CONFIRMATION.search(text)
    text = CONFIRMATION.sub("", text)
    instructions = {line for line in TEMPLATE.read_text().splitlines() if line[:1] not in ("", "#")}
    text = "\n".join(line for line in text.splitlines() if line.rstrip() not in instructions)
    page = check_docs.Page(check_docs.ROOT / "description", "", text, 0)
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
        yield (
            f"Shorten the description from {count} words to {MAX_WORDS} or fewer, "
            "not counting fenced code."
        )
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


def api(path: str, *arguments: str) -> Any:
    """Return the GitHub API response for a path in the repository."""
    result = subprocess.run(
        ["gh", "api", f"repos/{REPOSITORY}/{path}", *arguments],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    return json.loads(result.stdout)


def exemption(pull: dict[str, Any]) -> str | None:
    """Return the reason to skip a pull request, or None to check it."""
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
    pages = api(f"pulls/{number}/files?per_page=100", "--paginate", "--slurp")
    files = [file["filename"] for page in pages for file in page]
    found = list(problems(pull["title"], pull["body"] or "", files))
    for line in found:
        print(f"- {line}")
    if found:
        print(f"#{number} does not follow the contributing guide: {GUIDE}")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
