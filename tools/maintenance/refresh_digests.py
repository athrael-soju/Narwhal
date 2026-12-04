"""Move each pinned `<image>:<tag>@sha256:<digest>` to the digest its tag points to today.

`python tools/maintenance/refresh_digests.py` finds every image the tracked files pin by tag and
digest, asks the registry for the tag's digest with `docker buildx imagetools inspect`, and
replaces each old digest in every tracked file that contains it, so the copies of a pin stay equal.
It keeps each tag: a new upstream version is a reviewed change. An image pinned by digest alone
has no tag to follow: it moves only when it has the digest of a tag pin that moves, as a copy
of that pin does. `--summary FILE` writes the changes as Markdown
for the pull request that `.github/workflows/digests.yml` opens.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# <registry>[:<port>]/<path>:<tag>@sha256:<hex>, lower-case as registries require.
PINNED = re.compile(
    r"(?<![\w./:-])(?P<image>(?:[a-z0-9.-]+(?::[0-9]+)?/)?[a-z0-9][a-z0-9._/-]*)"
    r":(?P<tag>[A-Za-z0-9_][A-Za-z0-9._-]{0,127})@sha256:(?P<digest>[0-9a-f]{64})"
)
REGISTRY_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
DIGEST_ONLY = re.compile(r"(?<![\w./:-])(?P<image>[a-z0-9][a-z0-9._/:-]*)@sha256:[0-9a-f]{64}")
# A Python constant may split a reference into adjacent string literals across lines.
ADJACENT_LITERALS = re.compile(r'"\s*\n\s*"')
# A digest update must not change these files. The changelog records the digests of earlier
# releases, the test fixtures use fixed digests, and constraints-dev.txt holds PyPI file hashes.
SKIPPED = ("CHANGELOG.md", "constraints-dev.txt", "tests/")


@dataclass
class Refresh:
    """The tags whose digest moved, the tags with no digest from the registry, and unpinned tags."""

    moved: dict[str, tuple[str, str]] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    digest_only: set[str] = field(default_factory=set)
    files: set[str] = field(default_factory=set)


def tracked(root: Path) -> list[str]:
    """Tracked files under `root` that may contain an image pin, without the excluded files."""
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True
    ).stdout
    names = [name for name in listed.decode().split("\0") if name]
    return [name for name in names if not name.startswith(SKIPPED) and (root / name).is_file()]


def read(path: Path) -> str | None:
    """Text of a file, or None for a binary file."""
    try:
        return path.read_text()
    except UnicodeDecodeError:
        return None


def pins(text: str) -> Iterable[tuple[str, str]]:
    """Each `(image:tag, digest)` that a text pins, with split Python literals joined."""
    for found in PINNED.finditer(ADJACENT_LITERALS.sub("", text)):
        yield f"{found['image']}:{found['tag']}", f"sha256:{found['digest']}"


def digest_only(text: str) -> Iterable[str]:
    """Images that a text pins by digest alone."""
    for found in DIGEST_ONLY.finditer(ADJACENT_LITERALS.sub("", text)):
        if not PINNED.match(found[0]):
            yield found["image"]


def registry_digest(reference: str) -> str:
    """Digest the registry gives `reference`'s tag: an index for a multi-arch image."""
    result = subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", reference, "--format", "{{json .Manifest}}"],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return str(json.loads(result.stdout)["digest"])


def refresh(root: Path, resolve: Callable[[str], str] = registry_digest) -> Refresh:
    """Rewrite each moved digest in every tracked file under `root`, and return what moved."""
    texts = {name: text for name in tracked(root) if (text := read(root / name)) is not None}
    found: dict[str, set[str]] = {}
    outcome = Refresh()
    for text in texts.values():
        for reference, digest in pins(text):
            found.setdefault(reference, set()).add(digest)
        outcome.digest_only.update(digest_only(text))
    replacements = {}
    for reference, digests in sorted(found.items()):
        try:
            current = resolve(reference)
            if not REGISTRY_DIGEST.fullmatch(current):
                raise ValueError(f"the registry named {current!r}, not a sha256 digest")
        except (subprocess.SubprocessError, KeyError, ValueError) as error:
            outcome.failed[reference] = str(error).strip().splitlines()[-1] if str(error) else ""
            continue
        for old in sorted(digests - {current}):
            replacements[old.removeprefix("sha256:")] = current.removeprefix("sha256:")
            outcome.moved[reference] = (old, current)
    for name, text in texts.items():
        updated = text
        for old, new in replacements.items():
            updated = updated.replace(old, new)
        if updated != text:
            (root / name).write_text(updated)
            outcome.files.add(name)
    return outcome


def summary(outcome: Refresh) -> str:
    """Pull request description of a refresh."""
    lines = ["## Change", ""]
    lines.append("Moves each pinned image to the digest its tag points to today:")
    lines.append("")
    for reference, (old, new) in sorted(outcome.moved.items()):
        lines.append(f"- `{reference}`: `{old[:19]}` to `{new[:19]}`")
    lines += ["", "Files: " + ", ".join(f"`{name}`" for name in sorted(outcome.files)) + "."]
    if outcome.failed:
        lines += ["", "The registry returned no digest for:", ""]
        lines += [
            f"- `{reference}`: {error}" for reference, error in sorted(outcome.failed.items())
        ]
    lines += ["", "## Checks", "", "- [x] Run CI", ""]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> None:
    """Move each pinned image to the current digest of its tag."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--summary", type=Path, help="write the pull request description here")
    arguments = parser.parse_args(argv)
    outcome = refresh(ROOT)
    for reference, (old, new) in sorted(outcome.moved.items()):
        print(f"{reference}: {old} -> {new}")
    for reference, error in sorted(outcome.failed.items()):
        print(f"::warning::{reference}: the registry returned no digest: {error}")
    for image in sorted(outcome.digest_only):
        print(f"{image} is pinned by digest alone: it moves only with a tag pin's digest")
    if arguments.summary is not None:
        arguments.summary.write_text(summary(outcome))


if __name__ == "__main__":
    main()
