"""Release identity checks and publication of the GitHub release and its distributions."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.request
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DESCRIPTION = (
    "Check the release identity of the checkout and publish its GitHub release and distributions. "
    "check compares the version metadata and validates changelog fragments. candidate reports "
    "whether a commit is a release commit. pypi-status reports the state of the version on PyPI. "
    "check-distributions refuses distributions that PyPI or the GitHub release holds with other "
    "bytes. changelog compiles changelog.d fragments into CHANGELOG.md for the version. sync-pr "
    "compiles fragments, commits them to the release branch, and updates the release PR body. "
    "publish creates the tag and the GitHub release of HEAD and uploads the missing "
    "distributions. title checks the PR title for a conventional commit prefix."
)

REPOSITORY = "narwhal-inference/Narwhal"
RELEASE_BRANCH = "release-please--branches--main"
INITIAL_RELEASE_BRANCH = "release/v0.1.0"
VERSION = r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
HEADING = re.compile(
    rf"^## (?:v?({VERSION})|\[v?({VERSION})\](?:\([^\n]+\))?)"
    rf"(?: \((\d{{4}}-\d{{2}}-\d{{2}})\)| - (\d{{4}}-\d{{2}}-\d{{2}}))?$",
    re.M,
)
UNRELEASED = "## [Unreleased]"
TOWNCRIER_START = "<!-- towncrier release notes start -->"
UNRELEASED_LINK = re.compile(rf"^\[Unreleased\]: \S+/compare/v({VERSION})\.\.\.HEAD$", re.M)
FRAGMENTS_DIR = "changelog.d"
FRAGMENT_TYPES = frozenset(
    {"highlight", "breaking", "added", "changed", "deprecated", "removed", "security", "fixed"}
)
FRAGMENT_IGNORE = frozenset({"README.md", "_template.md.jinja", ".gitkeep"})
CREATE_COMMIT_MUTATION = """\
mutation($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) {
    commit { oid }
  }
}
"""
# The release workflow's attach job uploads these files after publish uploads the distributions.
ATTACHED_ASSETS = frozenset(
    {
        "narwhal-release-manifest.json",
        "narwhal-release-manifest.json.sigstore.json",
        "narwhal-inference.intoto.jsonl",
    }
)
COMPARE = f"https://github.com/{REPOSITORY}/compare"


def command(*args: str) -> str:
    """Output of a command that must succeed."""
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout.strip()


def api(path: str, *args: str) -> Any:
    """Response of the GitHub API for a path of the repository."""
    endpoint = f"repos/{REPOSITORY}"
    if path:
        endpoint += f"/{path}"
    result = command("gh", "api", endpoint, *args)
    return json.loads(result) if result else None


def one(pattern: str, text: str, name: str) -> str:
    """The only match of a pattern in a text."""
    values = re.findall(pattern, text, flags=re.M)
    if len(values) != 1:
        raise ValueError(f"Expected one {name}, found {len(values)}")
    return values[0]


def version(root: Path) -> str:
    """Package version, checked against the citation file."""
    value = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    if not re.fullmatch(VERSION, value):
        raise ValueError("Release versions must use MAJOR.MINOR.PATCH")
    citation = one(
        r'^version: [\'"]?([^\s\'"\n]+)[\'"]?$',
        (root / "CITATION.cff").read_text(),
        "citation version",
    )
    if citation != value:
        raise ValueError("Package and citation versions disagree")
    return value


def fragment_type(name: str) -> str | None:
    """Fragment type for a filename in changelog.d, or None when invalid."""
    if name in FRAGMENT_IGNORE or not name.endswith(".md") or name.startswith((".", "_")):
        return None
    parts = name[:-3].split(".")
    if len(parts) < 2 or not parts[0]:
        return None
    kind = parts[1] if len(parts) == 2 else (parts[-2] if parts[-1].isdigit() else parts[-1])
    return kind if kind in FRAGMENT_TYPES else None


def fragments(root: Path) -> list[Path]:
    """Sorted news fragment files under changelog.d, validated for name and content."""
    directory = root / FRAGMENTS_DIR
    if not directory.is_dir():
        return []
    found: list[Path] = []
    allowed = ", ".join(sorted(FRAGMENT_TYPES))
    for path in sorted(directory.iterdir()):
        if path.name in FRAGMENT_IGNORE:
            continue
        if not path.is_file() or fragment_type(path.name) is None:
            raise ValueError(
                f"Invalid changelog fragment {FRAGMENTS_DIR}/{path.name}. "
                f"Use <name>.<type>.md with type in: {allowed}"
            )
        if not path.read_text(encoding="utf-8").strip():
            raise ValueError(f"Empty changelog fragment: {FRAGMENTS_DIR}/{path.name}")
        found.append(path)
    return found


def notes(root: Path, expected: str) -> str:
    """Release notes of a version from the first section of the changelog."""
    text = (root / "CHANGELOG.md").read_text()
    matches = [m for m in HEADING.finditer(text) if (m[1] or m[2]) == expected]
    if len(matches) != 1:
        raise ValueError(
            f"Expected one finalized changelog section for {expected}. Add fragments under "
            f"{FRAGMENTS_DIR}/ and run python tools/maintenance/release.py changelog"
        )
    match = matches[0]
    first = re.search(r"^## (?!\[Unreleased\]$).+$", text, flags=re.M)
    if first is None or first.start() != match.start():
        raise ValueError("Release must be the first changelog section")
    body = re.split(r"^## ", text[match.end() :], maxsplit=1, flags=re.M)[0].strip()
    if not body:
        raise ValueError("Release notes are empty")
    return body


def section_date(root: Path, expected: str) -> str | None:
    """Release date from the changelog heading for expected, or None."""
    text = (root / "CHANGELOG.md").read_text()
    for match in HEADING.finditer(text):
        if (match[1] or match[2]) == expected:
            return match[3] or match[4]
    return None


def check_version_bump(value: str, body: str) -> None:
    """Check that the version bump matches Added and Breaking entries in the release notes."""
    major, minor, patch = (int(part) for part in value.split("."))
    has_breaking = "**Breaking:**" in body
    has_added = bool(re.search(r"^### Added$", body, re.M))
    if major >= 1 and has_breaking and (minor > 0 or patch > 0):
        suggestion = f"{major + 1}.0.0"
        raise ValueError(
            f"Release {value} contains **Breaking:** entries. "
            f"Bump to {suggestion} (for example with a 'Release-As: {suggestion}' footer)"
        )
    if patch > 0 and (has_added or has_breaking):
        reasons = []
        if has_added:
            reasons.append("### Added entries")
        if has_breaking:
            reasons.append("**Breaking:** entries")
        suggestion = f"{major}.{minor + 1}.0"
        raise ValueError(
            f"Patch release {value} contains {' and '.join(reasons)}. "
            f"Bump to {suggestion} (for example with a 'Release-As: {suggestion}' footer)"
        )


def update_compare_links(text: str, value: str) -> str:
    """Update the [Unreleased] compare link and add a compare link for value."""
    link = UNRELEASED_LINK.search(text)
    if link is None:
        raise ValueError("The changelog needs an [Unreleased] compare link ending in ...HEAD")
    previous = link[1]
    return UNRELEASED_LINK.sub(
        f"[Unreleased]: {COMPARE}/v{value}...HEAD\n[{value}]: {COMPARE}/v{previous}...v{value}",
        text,
        count=1,
    )


def build_changelog(root: Path, value: str, date: str) -> list[Path]:
    """Compile changelog.d fragments into CHANGELOG.md via Towncrier and return removed files."""
    found = fragments(root)
    if not found:
        raise ValueError(f"No changelog fragments found in {FRAGMENTS_DIR}/")
    changelog = root / "CHANGELOG.md"
    text = changelog.read_text(encoding="utf-8")
    if TOWNCRIER_START not in text:
        raise ValueError(f"The changelog needs the marker {TOWNCRIER_START!r}")
    if any((m[1] or m[2]) == value for m in HEADING.finditer(text)):
        raise ValueError(f"The changelog already has a section for {value}")
    if UNRELEASED_LINK.search(text) is None:
        raise ValueError("The changelog needs an [Unreleased] compare link ending in ...HEAD")
    subprocess.run(
        [sys.executable, "-m", "towncrier", "build", "--version", value, "--date", date, "--yes"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    changelog.write_text(
        update_compare_links(changelog.read_text(encoding="utf-8"), value),
        encoding="utf-8",
    )
    return found


def github_release_body(body: str) -> str:
    """Format notes for GitHub with highlights and breaking changes above a collapsed log."""
    sections = [
        section.strip()
        for section in re.split(r"(?=^### )", body.strip(), flags=re.M)
        if section.strip()
    ]
    if not sections or not sections[0].startswith("### Highlights"):
        return body.strip()
    highlights, details = sections[0], sections[1:]
    if not details:
        return highlights
    breaking: list[str] = []
    for section in details:
        for item in re.split(r"(?=^- )", section, flags=re.M):
            stripped = item.strip()
            if stripped.startswith("- **Breaking:** "):
                breaking.append("- " + stripped.removeprefix("- **Breaking:** "))
    parts = [highlights]
    if breaking:
        parts.append("### Breaking changes\n\n" + "\n".join(breaking))
    parts.append(
        "<details>\n<summary>Full changelog</summary>\n\n" + "\n\n".join(details) + "\n\n</details>"
    )
    return "\n\n".join(parts)


def release_pr_body(value: str, date: str, body: str) -> str:
    """Release pull request body containing the formatted GitHub release notes."""
    return (
        ":robot: I have created a release *beep* *boop*\n---\n\n\n"
        f"## [{value}] - {date}\n\n"
        f"{github_release_body(body)}\n\n"
        "---\n"
        "This PR was generated with "
        "[Release Please](https://github.com/googleapis/release-please). "
        "See [documentation](https://github.com/googleapis/release-please#release-please)."
    )


def commit_changelog(
    branch: str,
    head_oid: str,
    value: str,
    changelog: bytes,
    deleted: Sequence[str],
) -> None:
    """Commit the updated CHANGELOG.md and deleted fragments to branch via GitHub GraphQL API."""
    changes: dict[str, Any] = {
        "additions": [
            {"path": "CHANGELOG.md", "contents": base64.b64encode(changelog).decode("ascii")}
        ]
    }
    if deleted:
        changes["deletions"] = [{"path": path} for path in deleted]
    payload = {
        "query": CREATE_COMMIT_MUTATION,
        "variables": {
            "input": {
                "branch": {"repositoryNameWithOwner": REPOSITORY, "branchName": branch},
                "message": {"headline": f"docs: add the {value} release notes"},
                "expectedHeadOid": head_oid,
                "fileChanges": changes,
            }
        },
    }
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as tmp:
        json.dump(payload, tmp)
        tmp_path = Path(tmp.name)
    try:
        result = json.loads(command("gh", "api", "graphql", "--input", str(tmp_path)))
        if result.get("errors"):
            raise ValueError(f"GitHub GraphQL error: {result['errors']}")
    finally:
        tmp_path.unlink(missing_ok=True)


def update_pr_body(number: int, body: str) -> None:
    """Update the body of a pull request using a temporary file."""
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as tmp:
        tmp.write(body)
        tmp_path = Path(tmp.name)
    try:
        command("gh", "pr", "edit", str(number), "--repo", REPOSITORY, "--body-file", str(tmp_path))
    finally:
        tmp_path.unlink(missing_ok=True)


def sync_release_pr(root: Path, branch: str, number: int, date: str) -> bool:
    """Compile pending fragments onto branch and sync the release PR body with CHANGELOG.md.

    Returns True when the release notes are finalized and synced, or False when no fragments exist.
    """
    value = version(root)
    try:
        body = notes(root, value)
        pending = fragments(root)
    except ValueError:
        body = ""
        pending = fragments(root)
    if body and not pending:
        update_pr_body(number, release_pr_body(value, section_date(root, value) or date, body))
        return True
    if not pending:
        return False
    head_oid = command("git", "rev-parse", "HEAD")
    removed = build_changelog(root, value, date)
    deleted = [path.relative_to(root).as_posix() for path in removed]
    commit_changelog(branch, head_oid, value, (root / "CHANGELOG.md").read_bytes(), deleted)
    update_pr_body(number, release_pr_body(value, date, notes(root, value)))
    return True


def validate(root: Path, tag: str | None = None) -> str:
    """Package version, checked against the release manifest, the tag and the changelog."""
    value = version(root)
    manifest = json.loads((root / ".release-please-manifest.json").read_text())
    if manifest.get(".") != value:
        raise ValueError("Release manifest and package version disagree")
    if tag is not None and tag != f"v{value}":
        raise ValueError("Release tag and package version disagree")
    pending = fragments(root)
    if pending:
        names = ", ".join(path.relative_to(root).as_posix() for path in pending)
        raise ValueError(
            f"Uncompiled changelog fragments remain: {names}. "
            "Run python tools/maintenance/release.py changelog"
        )
    body = notes(root, value)
    check_version_bump(value, body)
    return value


def release_pr(pr: dict, sha: str, value: str) -> bool:
    """Whether a pull request is the merged release PR of a commit."""
    labels = {label["name"] for label in pr["labels"]}
    branch = pr["head"]["ref"]
    return (
        bool(pr.get("merged_at"))
        and pr["merge_commit_sha"] == sha
        and pr["base"]["ref"] == "main"
        and (branch == RELEASE_BRANCH or (value == "0.1.0" and branch == INITIAL_RELEASE_BRANCH))
        and pr["head"]["repo"] is not None
        and pr["head"]["repo"]["full_name"] == REPOSITORY
        and bool(labels & {"autorelease: pending", "autorelease: tagged"})
    )


def candidate(root: Path) -> tuple[str, int | None] | None:
    """Version and release PR number when HEAD is a release commit, or None."""
    sha = command("git", "rev-parse", "HEAD")
    command("git", "diff", "--exit-code", "HEAD")
    command("git", "merge-base", "--is-ancestor", sha, "origin/main")
    value = version(root)
    prs = [pr for pr in api(f"commits/{sha}/pulls") if release_pr(pr, sha, value)]
    if not prs:
        if (
            value == "0.1.0"
            and command("git", "rev-parse", "origin/main") == sha
            and len(command("git", "rev-list", "--parents", "-n", "1", "HEAD").split()) == 1
        ):
            return validate(root), None
        return None
    if len(prs) != 1:
        raise ValueError("Multiple release PRs identify this commit")
    return validate(root), prs[0]["number"]


def candidate_ref(sha: str) -> tuple[str, int | None] | None:
    """Version and release PR number when the given commit is a release commit, or None."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Release candidate must be a full commit SHA")
    if command("git", "cat-file", "-t", sha) != "commit":
        raise ValueError("Release candidate must identify a commit")
    command("git", "merge-base", "--is-ancestor", sha, "origin/main")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for name in (
            "pyproject.toml",
            "CITATION.cff",
            ".release-please-manifest.json",
            "CHANGELOG.md",
        ):
            (root / name).write_text(command("git", "show", f"{sha}:{name}"))
        value = version(root)
        prs = [pr for pr in api(f"commits/{sha}/pulls") if release_pr(pr, sha, value)]
        if not prs:
            if (
                value == "0.1.0"
                and command("git", "rev-parse", "origin/main") == sha
                and len(command("git", "rev-list", "--parents", "-n", "1", sha).split()) == 1
            ):
                return validate(root), None
            return None
        if len(prs) != 1:
            raise ValueError("Multiple release PRs identify this commit")
        return validate(root), prs[0]["number"]


def asset_matches(asset: dict, path: Path) -> bool:
    """Whether a release asset has the content of a local file."""
    expected = hashlib.sha256(path.read_bytes()).hexdigest()
    digest = asset.get("digest")
    if digest:
        return digest == f"sha256:{expected}"
    data = subprocess.run(
        [
            "gh",
            "api",
            f"repos/{REPOSITORY}/releases/assets/{asset['id']}",
            "-H",
            "Accept: application/octet-stream",
        ],
        check=True,
        capture_output=True,
    ).stdout
    return hashlib.sha256(data).hexdigest() == expected


def verify_assets(assets: list[dict], files: dict[str, Path]) -> set[str]:
    """Names of the release assets, each checked against its local file."""
    existing = set()
    for asset in assets:
        name = asset["name"]
        if name in existing or name not in files or not asset_matches(asset, files[name]):
            raise ValueError(f"Existing release asset differs: {name}")
        existing.add(name)
    return existing


def verify_distributions(release: dict, files: dict[str, Path]) -> set[str]:
    """Names of the verified distributions in a release."""
    assets = [asset for asset in release["assets"] if asset["name"] not in ATTACHED_ASSETS]
    return verify_assets(assets, files)


def pypi_status(root: Path, dist: Path) -> str:
    """State of the version on PyPI: missing, partial or matching."""
    value = validate(root)
    files = {path.name: path for path in dist.iterdir() if path.is_file()}
    expected = {f"narwhal_inference-{value}-py3-none-any.whl", f"narwhal_inference-{value}.tar.gz"}
    if set(files) != expected:
        raise ValueError("Expected exactly the versioned wheel and source archive")
    url = f"https://pypi.org/pypi/narwhal-inference/{value}/json"
    try:
        with urllib.request.urlopen(url, timeout=15) as response:
            release = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return "missing"
        raise
    uploaded = {file["filename"]: file for file in release["urls"]}
    if not set(uploaded) <= expected or any(
        uploaded[name]["digests"]["sha256"] != hashlib.sha256(path.read_bytes()).hexdigest()
        for name, path in files.items()
        if name in uploaded
    ):
        raise ValueError(f"PyPI version {value} contains different distribution files")
    return "matching" if set(uploaded) == expected else "partial"


def check_distributions(root: Path, dist: Path) -> None:
    """Refuse distributions that differ from those PyPI or the GitHub release already have."""
    pypi_status(root, dist)
    release = release_by_tag(f"v{validate(root)}")
    if release is not None:
        files = {path.name: path for path in dist.iterdir() if path.is_file()}
        verify_assets([asset for asset in release["assets"] if asset["name"] in files], files)


def release_by_tag(tag: str) -> dict | None:
    """GitHub release of a tag, or None."""
    pages = json.loads(
        command("gh", "api", "--paginate", "--slurp", f"repos/{REPOSITORY}/releases")
    )
    found = [release for page in pages for release in page if release["tag_name"] == tag]
    if len(found) > 1:
        raise ValueError("Duplicate release tag")
    return found[0] if found else None


def publish(root: Path, dist: Path) -> None:
    """Create the tag and the GitHub release of HEAD and upload the missing distributions."""
    if os.environ.get("NARWHAL_RELEASES_ENABLED") != "true":
        raise ValueError("Release publication is disabled")
    if api("")["private"]:
        raise ValueError("Public releases require the launch cutover first")
    selected = candidate(root)
    if selected is None:
        raise ValueError("This commit is not a merged release PR")
    value, number = selected
    tag = f"v{value}"
    sha = command("git", "rev-parse", "HEAD")
    files = {p.name: p for p in dist.iterdir() if p.is_file()}
    expected = {f"narwhal_inference-{value}-py3-none-any.whl", f"narwhal_inference-{value}.tar.gz"}
    if set(files) != expected:
        raise ValueError("Expected exactly the versioned wheel and source archive")
    body = github_release_body(notes(root, value))
    refs = command("git", "ls-remote", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
    if refs:
        resolved = dict(line.split()[::-1] for line in refs.splitlines())
        target = resolved.get(f"refs/tags/{tag}^{{}}", resolved.get(f"refs/tags/{tag}"))
        if target != sha:
            raise ValueError("Existing tag points to a different commit")
    else:
        api("git/refs", "--method", "POST", "-f", f"ref=refs/tags/{tag}", "-f", f"sha={sha}")
    release = release_by_tag(tag)
    if release is None:
        release = api(
            "releases",
            "--method",
            "POST",
            "-f",
            f"tag_name={tag}",
            "-f",
            f"target_commitish={sha}",
            "-f",
            f"name=Narwhal {tag}",
            "-f",
            f"body={body}",
            "-F",
            "draft=false",
        )
    if release["body"].strip() != body:
        raise ValueError("Existing release notes differ from the reviewed changelog")
    existing = verify_distributions(release, files)
    missing = sorted(set(files) - existing)
    for name in missing:
        command("gh", "release", "upload", tag, str(files[name]), "--repo", REPOSITORY)
    release = api(f"releases/{release['id']}")
    if verify_distributions(release, files) != set(files):
        raise ValueError("Release assets are incomplete")
    if release["draft"]:
        raise ValueError("Release is still a draft")
    if number is not None:
        command(
            "gh",
            "pr",
            "edit",
            str(number),
            "--repo",
            REPOSITORY,
            "--remove-label",
            "autorelease: pending",
            "--add-label",
            "autorelease: tagged",
        )
    print(f"Published {tag} at {sha}")


def check_title(title: str) -> None:
    """Check that a PR title has a conventional commit prefix."""
    if not re.fullmatch(
        r"(?:feat|fix|perf|docs|ci|build|test|refactor|chore|revert)(?:\([^()\n]+\))?!?: \S[^\n]*",
        title,
    ):
        raise ValueError(
            "PR title must use a conventional prefix, for example: fix: preserve queued requests"
        )


def main() -> None:
    """Run one release action."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "action",
        choices=[
            "check",
            "candidate",
            "changelog",
            "sync-pr",
            "publish",
            "pypi-status",
            "check-distributions",
            "title",
        ],
        help="release action to run",
    )
    parser.add_argument(
        "--release",
        action="store_true",
        help="check the version against the release manifest and the changelog as "
        "well. Applies to check",
    )
    parser.add_argument(
        "--tag",
        help="release tag that must equal v<version>. Applies to check, which then "
        "also checks the release manifest and the changelog",
    )
    parser.add_argument(
        "--date",
        default=datetime.now(UTC).date().isoformat(),
        help="release date of the changelog section. Applies to changelog and sync-pr "
        "(default: today, UTC)",
    )
    parser.add_argument(
        "--branch",
        default=RELEASE_BRANCH,
        help="release branch to commit notes to. Applies to sync-pr (default: %(default)s)",
    )
    parser.add_argument(
        "--pr",
        type=int,
        help="pull request number whose description to update. Applies to sync-pr",
    )
    parser.add_argument(
        "--sha",
        help="full SHA of the commit that candidate examines (default: HEAD)",
    )
    parser.add_argument(
        "--dist",
        type=Path,
        default=Path("dist"),
        help="directory of the distribution files. Applies to pypi-status, "
        "check-distributions and publish (default: %(default)s)",
    )
    args = parser.parse_args()
    root = Path.cwd()
    try:
        if args.action == "title":
            check_title(os.environ["PR_TITLE"])
        elif args.action == "check":
            if args.release or args.tag:
                value = validate(root, args.tag)
            else:
                value = version(root)
                fragments(root)
            print(f"Version metadata agrees at {value}")
        elif args.action == "changelog":
            value = version(root)
            removed = build_changelog(root, value, args.date)
            print(f"Compiled {len(removed)} changelog fragment(s) into {value}")
        elif args.action == "sync-pr":
            if args.pr is None:
                raise ValueError("--pr is required for sync-pr")
            synced = sync_release_pr(root, args.branch, args.pr, args.date)
            if synced:
                print(f"Synced release notes on PR #{args.pr}")
            else:
                print(f"No changelog fragments in {FRAGMENTS_DIR}/; skipped PR #{args.pr}")
        elif args.action == "candidate":
            selected = candidate_ref(args.sha) if args.sha else candidate(root)
            with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
                output.write(f"release={'true' if selected else 'false'}\n")
                if selected:
                    output.write(f"version={selected[0]}\n")
                    output.write(f"sha={args.sha or command('git', 'rev-parse', 'HEAD')}\n")
        elif args.action == "pypi-status":
            status = pypi_status(root, args.dist)
            with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
                output.write(f"status={status}\n")
            print(f"PyPI release status: {status}")
        elif args.action == "check-distributions":
            check_distributions(root, args.dist)
            print("Neither PyPI nor the GitHub release holds other distribution files")
        else:
            publish(root, args.dist)
    except (ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
