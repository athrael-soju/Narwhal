"""Check of the local links and anchors in the tracked Markdown files."""

from __future__ import annotations

import argparse
import html
import re
import subprocess
import sys
import unicodedata
from pathlib import Path
from urllib.parse import unquote, urlsplit

DESCRIPTION = (
    "Check the local links and anchors of the tracked Markdown files, print each dangling link "
    "and exit 1 when there is one."
)

LINK = re.compile(r"\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
IMAGE_LINK = re.compile(r"\[!\[[^\]]*\]\([^)\s]+\)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
HTML_LINK = re.compile(r"<(?:a|img)\b[^>]*?\b(?:href|src)\s*=\s*[\"']([^\"']+)[\"']", re.I)
ROOT = Path(__file__).resolve().parents[2]
CANONICAL = "/narwhal-inference/Narwhal/"
SITE = "docs.narwhal-inference.com"


def tracked_markdown() -> list[Path]:
    """Markdown files tracked by git."""
    out = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--", "*.md"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [ROOT / line for line in out.stdout.splitlines() if (ROOT / line).is_file()]


def prose(text: str) -> str:
    """Markdown text with its fenced code blocks blanked."""
    lines = []
    fence = ""
    for line in text.splitlines():
        match = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if match:
            marker = match[1]
            if not fence:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = ""
            lines.append("")
        elif not fence:
            lines.append(line)
    return "\n".join(lines)


def anchors(text: str) -> set[str]:
    """Anchors of a Markdown text, from its headings and its HTML id and name attributes."""
    result = set(re.findall(r'<[^>]+(?:id|name)=["\']([^"\']+)["\']', text))
    used: set[str] = set()
    previous = ""
    for line in text.splitlines():
        match = re.match(r"^ {0,3}#{1,6}\s+(.+?)(?:\s+#+)?\s*$", line)
        title = match[1] if match else ""
        if previous.strip() and re.fullmatch(r" {0,3}(?:=+|-+)\s*", line):
            title = previous.strip()
        previous = line
        if not title:
            continue
        title = LINK.sub(lambda m: m[1], title)
        title = html.unescape(re.sub(r"<[^>]+>", "", title)).lower()
        slug = "".join(
            c for c in title if c in "_-" or not unicodedata.category(c).startswith(("P", "S", "C"))
        ).replace(" ", "-")
        candidate, number = slug, 0
        while candidate in used:
            number += 1
            candidate = f"{slug}-{number}"
        used.add(candidate)
        result.add(candidate)
    return result


def local_target(md: Path, target: str, root: Path) -> tuple[Path, str] | None:
    """File and fragment named by a link, or None for a link that leaves the repository."""
    url = urlsplit(target)
    path = unquote(url.path)
    if url.scheme or url.netloc:
        host = url.netloc.lower()
        if host == SITE:
            clean = path.strip("/")
            page = root / "docs" / f"{clean}.md"
            destination = page if clean and page.is_file() else root / "docs" / clean / "index.md"
        elif host == "github.com" and path.startswith(CANONICAL):
            relative = path[len(CANONICAL) :]
            if not relative.startswith(("blob/main/", "tree/main/")):
                return None
            destination = root / relative.split("/", 2)[2]
        else:
            return None
    else:
        destination = md.parent / path if path else md
    return destination, unquote(url.fragment)


def dangling(files: list[Path], root: Path = ROOT) -> list[str]:
    """Links that name a missing path or a missing anchor."""
    bad = []
    cache: dict[Path, set[str]] = {}
    for md in files:
        text = prose(md.read_text())
        targets = [target for _, target in LINK.findall(text)]
        targets += IMAGE_LINK.findall(text) + HTML_LINK.findall(text)
        for target in targets:
            resolved = local_target(md, target, root)
            if resolved is None:
                continue
            path, fragment = resolved
            if not path.exists():
                bad.append(f"{md}: {target} (missing path)")
            elif fragment and path.suffix.lower() == ".md":
                if path not in cache:
                    cache[path] = anchors(prose(path.read_text()))
                if fragment not in cache[path]:
                    bad.append(f"{md}: {target} (missing anchor)")
    return bad


def main() -> int:
    """Print the dangling links and return 1 when there are any."""
    argparse.ArgumentParser(description=DESCRIPTION).parse_args()
    bad = dangling(tracked_markdown())
    for line in bad:
        print(line)
    if bad:
        print(f"{len(bad)} dangling link(s)", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
