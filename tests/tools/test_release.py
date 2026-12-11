"""Tests for release validation, candidate detection, PyPI status and publication."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import urllib.error
from pathlib import Path

import pytest

from tools.maintenance import release

REPO_ROOT = Path(__file__).resolve().parents[2]
TOWNCRIER_CONFIG = REPO_ROOT.joinpath("pyproject.toml").read_text().split("[tool.towncrier]", 1)[1]
TOWNCRIER_TEMPLATE = REPO_ROOT.joinpath("changelog.d", "_template.md.jinja").read_text()

SHA = "a" * 40
API = f"repos/{release.REPOSITORY}"
NOTES = "### Bug Fixes\n\n* keep queued requests"
CHANGELOG = (
    "# Changelog\n\n"
    f"## [1.2.3](https://github.com/x/compare/v1.2.2...v1.2.3) (2026-11-30)\n\n{NOTES}\n\n"
    "## 1.2.2\n\n* older\n"
)
WHEEL = "narwhal_inference-1.2.3-py3-none-any.whl"
SDIST = "narwhal_inference-1.2.3.tar.gz"
PYPI = "https://pypi.org/pypi/narwhal-inference/1.2.3/json"


def metadata(version: str = "1.2.3", changelog: str = CHANGELOG) -> dict[str, str]:
    """Release metadata files that agree on one version."""
    return {
        "pyproject.toml": f'[project]\nname = "narwhal-inference"\nversion = "{version}"\n',
        "CITATION.cff": f"cff-version: 1.2.0\ntitle: Narwhal\nversion: '{version}'\n",
        ".release-please-manifest.json": json.dumps({".": version}),
        "CHANGELOG.md": changelog.replace("1.2.3", version),
    }


@pytest.fixture
def root(tree):
    """Repository root with release metadata at 1.2.3."""
    return tree(metadata())


@pytest.fixture
def dist(tree):
    """Distribution directory with the wheel and the sdist of 1.2.3."""
    return tree({f"dist/{WHEEL}": b"wheel", f"dist/{SDIST}": b"sdist"}) / "dist"


def merged_pr(**changes: object) -> dict:
    """Merged release-please pull request, with the given fields changed."""
    pr = {
        "number": 42,
        "merged_at": "2026-11-30T00:00:00Z",
        "merge_commit_sha": SHA,
        "base": {"ref": "main"},
        "head": {"ref": release.RELEASE_BRANCH, "repo": {"full_name": release.REPOSITORY}},
        "labels": [{"name": "autorelease: pending"}],
    }
    return pr | changes


@pytest.fixture
def git(fp):
    """Function that fakes the git and GitHub answers about the HEAD commit."""

    def answer(prs: list[dict]) -> None:
        fp.register(["git", "rev-parse", "HEAD"], stdout=SHA, occurrences=2)
        fp.register(["git", "diff", "--exit-code", "HEAD"])
        fp.register(["git", "merge-base", "--is-ancestor", SHA, "origin/main"])
        fp.register(["gh", "api", f"{API}/commits/{SHA}/pulls"], stdout=json.dumps(prs))

    return answer


def test_validate_returns_the_version_the_metadata_agrees_on(root):
    assert release.validate(root, "v1.2.3") == "1.2.3"


@pytest.mark.parametrize(
    "heading",
    [
        "## 1.2.3",
        "## v1.2.3 (2026-11-30)",
        "## [v1.2.3](https://example.com/c)",
        "## [1.2.3] - 2026-11-30",
    ],
)
def test_notes_returns_the_body_of_the_first_section(tree, heading):
    root = tree({"CHANGELOG.md": f"# Changelog\n\n{heading}\n\n{NOTES}\n\n## 1.2.2\n\nold\n"})

    assert release.notes(root, "1.2.3") == NOTES


def test_notes_skips_the_unreleased_section(tree):
    root = tree(
        {"CHANGELOG.md": f"# Changelog\n\n## [Unreleased]\n\n## [1.2.3] - 2026-11-30\n\n{NOTES}\n"}
    )

    assert release.notes(root, "1.2.3") == NOTES


UNRELEASED = (
    "# Changelog\n\n## [Unreleased]\n\n"
    f"{release.TOWNCRIER_START}\n\n"
    "## [1.2.2] - 2026-11-01\n\n### Added\n\n- Older.\n\n"
    f"[Unreleased]: {release.COMPARE}/v1.2.2...HEAD\n"
    f"[1.2.2]: {release.COMPARE}/v1.2.1...v1.2.2\n"
)


def towncrier_tree(
    tree,
    version: str = "1.2.3",
    changelog: str = UNRELEASED,
    extra: dict[str, str] | None = None,
) -> Path:
    """Repository root configured for Towncrier with optional changelog fragments."""
    files = {
        "pyproject.toml": (
            f'[project]\nname = "narwhal-inference"\nversion = "{version}"\n\n'
            f"[tool.towncrier]{TOWNCRIER_CONFIG}"
        ),
        "CITATION.cff": f"cff-version: 1.2.0\ntitle: Narwhal\nversion: '{version}'\n",
        ".release-please-manifest.json": json.dumps({".": version}),
        "CHANGELOG.md": changelog,
        "changelog.d/_template.md.jinja": TOWNCRIER_TEMPLATE,
        "changelog.d/README.md": "# Fragments\n",
    }
    if extra:
        files |= extra
    return tree(files)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("01-vllm.highlight.md", "highlight"),
        ("101.fixed.md", "fixed"),
        ("journal-rotation.added.md", "added"),
        ("1050.breaking.1.md", "breaking"),
        ("1050.security.md", "security"),
        ("README.md", None),
        ("_template.md.jinja", None),
        (".gitkeep", None),
        ("101.bugfix.md", None),
        ("fixed.md", None),
        ("101.fixed.txt", None),
    ],
)
def test_fragment_type_parses_valid_names_and_rejects_others(name, expected):
    assert release.fragment_type(name) == expected


def test_build_changelog_compiles_fragments_and_updates_compare_links(tree):
    root = towncrier_tree(
        tree,
        version="0.57.0",
        extra={
            "changelog.d/b-second.highlight.md": "Alpha highlight.\n",
            "changelog.d/a-first.highlight.md": "Zulu highlight.\n",
            "changelog.d/101.added.md": "Add `--dry-run` to `narwhal deploy plan`.\n",
            "changelog.d/102.breaking.md": "Require `http://` on engine URLs.\n",
            "changelog.d/103.changed.md": "- Raise default timeout to 30 seconds.\n",
            "changelog.d/104.fixed.md": "The router keeps queued requests.\n",
        },
    )

    removed = release.build_changelog(root, "0.57.0", "2026-12-10")

    assert [path.name for path in removed] == [
        "101.added.md",
        "102.breaking.md",
        "103.changed.md",
        "104.fixed.md",
        "a-first.highlight.md",
        "b-second.highlight.md",
    ]
    assert release.fragments(root) == []
    assert release.validate(root) == "0.57.0"
    assert release.notes(root, "0.57.0") == (
        "### Highlights\n\n"
        "- Zulu highlight.\n"
        "- Alpha highlight.\n\n"
        "### Added\n\n"
        "- Add `--dry-run` to `narwhal deploy plan`.\n\n"
        "### Changed\n\n"
        "- **Breaking:** Require `http://` on engine URLs.\n"
        "- Raise default timeout to 30 seconds.\n\n"
        "### Fixed\n\n"
        "- The router keeps queued requests."
    )
    text = (root / "CHANGELOG.md").read_text()
    assert f"[Unreleased]: {release.COMPARE}/v0.57.0...HEAD\n" in text
    assert f"[0.57.0]: {release.COMPARE}/v1.2.2...v0.57.0\n" in text


@pytest.mark.parametrize(
    ("changelog", "extra", "match"),
    [
        (UNRELEASED, {}, "No changelog fragments"),
        (UNRELEASED, {"changelog.d/1.bugfix.md": "x\n"}, "Invalid changelog fragment"),
        (UNRELEASED, {"changelog.d/1.fixed.md": "  \n"}, "Empty changelog fragment"),
        (
            UNRELEASED.replace(f"{release.TOWNCRIER_START}\n\n", ""),
            {"changelog.d/1.fixed.md": "Fix.\n"},
            "marker",
        ),
        (
            UNRELEASED.replace("[Unreleased]: ", "[Later]: "),
            {"changelog.d/1.fixed.md": "Fix.\n"},
            "compare link",
        ),
        (
            UNRELEASED.replace("1.2.2] - 2026-11-01", "1.2.3] - 2026-11-01"),
            {"changelog.d/1.fixed.md": "Fix.\n"},
            "already has a section",
        ),
    ],
    ids=["no-fragments", "bad-name", "empty-fragment", "no-marker", "no-link", "released"],
)
def test_build_changelog_refuses_invalid_inputs(tree, changelog, extra, match):
    root = towncrier_tree(tree, changelog=changelog, extra=extra)

    with pytest.raises(ValueError, match=match):
        release.build_changelog(root, "1.2.3", "2026-12-10")


@pytest.mark.parametrize(
    ("version", "body", "match"),
    [
        ("0.56.1", "### Added\n\n- Feature.", "Bump to 0.57.0"),
        ("0.56.1", "### Changed\n\n- **Breaking:** Drop flag.", "Bump to 0.57.0"),
        ("1.2.0", "### Changed\n\n- **Breaking:** Drop flag.", "Bump to 2.0.0"),
        ("1.2.3", "### Changed\n\n- **Breaking:** Drop flag.", "Bump to 2.0.0"),
    ],
    ids=["pre-major-added", "pre-major-breaking", "post-major-minor-breaking", "post-major-patch"],
)
def test_check_version_bump_rejects_mismatched_semver(version, body, match):
    with pytest.raises(ValueError, match=match):
        release.check_version_bump(version, body)


@pytest.mark.parametrize(
    ("version", "body"),
    [
        ("0.56.1", "### Fixed\n\n- Fix a bug."),
        ("0.56.1", "### Highlights\n\n- Fix startup stall.\n\n### Fixed\n\n- Fix a bug."),
        ("0.57.0", "### Added\n\n- Feature.\n\n### Changed\n\n- **Breaking:** Drop flag."),
        ("1.3.0", "### Added\n\n- Feature."),
        ("2.0.0", "### Changed\n\n- **Breaking:** Drop flag."),
    ],
)
def test_check_version_bump_accepts_matching_semver(version, body):
    release.check_version_bump(version, body)


def test_validate_rejects_uncompiled_fragments(tree):
    root = towncrier_tree(
        tree,
        version="1.2.3",
        changelog=CHANGELOG,
        extra={"changelog.d/99.fixed.md": "Still pending.\n"},
    )

    with pytest.raises(ValueError, match="Uncompiled changelog fragments"):
        release.validate(root)


def test_commit_changelog_sends_large_payload_via_graphql_input_file(monkeypatch):
    captured: dict[str, object] = {}

    def fake_run(args: tuple[str, ...], **_: object) -> subprocess.CompletedProcess[str]:
        input_path = Path(args[args.index("--input") + 1])
        captured["payload"] = json.loads(input_path.read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(
            args, 0, stdout=json.dumps({"data": {"createCommitOnBranch": {"commit": {"oid": SHA}}}})
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    large = b"x" * 200_000

    release.commit_changelog(
        release.RELEASE_BRANCH, SHA, "0.57.0", large, ["changelog.d/1.fixed.md"]
    )

    variables = captured["payload"]["variables"]["input"]  # type: ignore[index]
    assert variables["branch"]["branchName"] == release.RELEASE_BRANCH
    assert variables["expectedHeadOid"] == SHA
    assert base64.b64decode(variables["fileChanges"]["additions"][0]["contents"]) == large
    assert variables["fileChanges"]["deletions"] == [{"path": "changelog.d/1.fixed.md"}]


def test_sync_release_pr_compiles_commits_and_updates_pr_body(tree, monkeypatch):
    root = towncrier_tree(
        tree,
        version="0.56.1",
        extra={"changelog.d/104.fixed.md": "The router keeps queued requests.\n"},
    )
    committed: list[tuple[str, str, str, bytes, list[str]]] = []
    bodies: list[tuple[int, str]] = []
    monkeypatch.setattr(
        release, "command", lambda *args: SHA if args[:2] == ("git", "rev-parse") else ""
    )
    monkeypatch.setattr(
        release,
        "commit_changelog",
        lambda branch, oid, value, data, deleted: committed.append(
            (branch, oid, value, data, list(deleted))
        ),
    )
    monkeypatch.setattr(release, "update_pr_body", lambda num, body: bodies.append((num, body)))

    assert release.sync_release_pr(root, release.RELEASE_BRANCH, 1074, "2026-12-10") is True
    assert len(committed) == 1
    assert committed[0][4] == ["changelog.d/104.fixed.md"]
    assert bodies[0][0] == 1074
    assert "## [0.56.1] - 2026-12-10" in bodies[0][1]
    assert "- The router keeps queued requests." in bodies[0][1]


def test_sync_release_pr_returns_false_when_no_fragments_exist(tree, monkeypatch):
    root = towncrier_tree(tree, version="0.56.1")
    called: list[int] = []
    monkeypatch.setattr(release, "update_pr_body", lambda num, _: called.append(num))

    assert release.sync_release_pr(root, release.RELEASE_BRANCH, 1074, "2026-12-10") is False
    assert called == []


def test_github_release_body_collapses_details_below_highlights_and_breaking():
    body = (
        "### Highlights\n\n"
        "- **Fast bursts:** Cut p90 TTFT under bursts.\n\n"
        "### Added\n\n"
        "- Add `ttft_queue_b`.\n\n"
        "### Changed\n\n"
        "- **Breaking:** Drop old flag.\n"
        "- Refine image estimates.\n\n"
        "### Fixed\n\n"
        "- Keep engines in placement on EMFILE."
    )

    assert release.github_release_body(body) == (
        "### Highlights\n\n"
        "- **Fast bursts:** Cut p90 TTFT under bursts.\n\n"
        "### Breaking changes\n\n"
        "- Drop old flag.\n\n"
        "<details>\n<summary>Full changelog</summary>\n\n"
        "### Added\n\n"
        "- Add `ttft_queue_b`.\n\n"
        "### Changed\n\n"
        "- **Breaking:** Drop old flag.\n"
        "- Refine image estimates.\n\n"
        "### Fixed\n\n"
        "- Keep engines in placement on EMFILE.\n\n"
        "</details>"
    )


def test_github_release_body_omits_breaking_heading_when_none_present():
    body = "### Highlights\n\n- Faster startup.\n\n### Fixed\n\n- Warm up kernels."

    assert release.github_release_body(body) == (
        "### Highlights\n\n"
        "- Faster startup.\n\n"
        "<details>\n<summary>Full changelog</summary>\n\n"
        "### Fixed\n\n"
        "- Warm up kernels.\n\n"
        "</details>"
    )


@pytest.mark.parametrize(
    "body",
    [
        "### Fixed\n\n- Keep queued requests.",
        "### Highlights\n\n- Standalone summary.",
    ],
    ids=["no-highlights", "highlights-only"],
)
def test_github_release_body_keeps_single_view_without_details_block(body):
    assert release.github_release_body(body) == body


def test_sync_release_pr_formats_github_body_while_keeping_full_changelog(tree, monkeypatch):
    root = towncrier_tree(
        tree,
        version="0.58.0",
        extra={
            "changelog.d/a-summary.highlight.md": "**Headline:** Faster bursts.\n",
            "changelog.d/101.breaking.md": "Reject unknown media.\n",
            "changelog.d/102.fixed.md": "Raise open-file limit.\n",
        },
    )
    committed: list[bytes] = []
    bodies: list[str] = []
    monkeypatch.setattr(
        release, "command", lambda *args: SHA if args[:2] == ("git", "rev-parse") else ""
    )
    monkeypatch.setattr(
        release, "commit_changelog", lambda _b, _o, _v, data, _d: committed.append(data)
    )
    monkeypatch.setattr(release, "update_pr_body", lambda _num, body: bodies.append(body))

    assert release.sync_release_pr(root, release.RELEASE_BRANCH, 1104, "2026-12-11") is True
    changelog_text = committed[0].decode("utf-8")
    assert "<details>" not in changelog_text
    assert "### Highlights" in changelog_text
    assert "### Breaking changes\n\n- Reject unknown media." in bodies[0]
    assert "<details>\n<summary>Full changelog</summary>" in bodies[0]


@pytest.mark.parametrize(
    ("name", "text", "match"),
    [
        ("pyproject.toml", '[project]\nversion = "1.2"\n', "MAJOR.MINOR.PATCH"),
        ("pyproject.toml", '[project]\nversion = "01.2.3"\n', "MAJOR.MINOR.PATCH"),
        ("CITATION.cff", "version: 1.2.4\n", "citation versions disagree"),
        ("CITATION.cff", "version: 1.2.3\nversion: 1.2.3\n", "one citation version, found 2"),
        (".release-please-manifest.json", '{".": "1.2.2"}', "manifest and package"),
        ("CHANGELOG.md", "# Changelog\n\n## Unreleased\n\nx\n", "one finalized changelog section"),
        ("CHANGELOG.md", CHANGELOG + "\n## 1.2.3\n\nagain\n", "one finalized changelog section"),
        ("CHANGELOG.md", "## 1.2.4\n\nnew\n\n## 1.2.3\n\nx\n", "first changelog section"),
        ("CHANGELOG.md", "## 1.2.3\n\n## 1.2.2\n\nx\n", "notes are empty"),
    ],
    ids=[
        "short-version",
        "leading-zero",
        "citation-differs",
        "two-citation-versions",
        "manifest-differs",
        "no-section",
        "two-sections",
        "not-first",
        "empty-notes",
    ],
)
def test_validate_rejects_metadata_that_disagrees(root, name, text, match):
    (root / name).write_text(text)

    with pytest.raises(ValueError, match=match):
        release.validate(root)


def test_validate_rejects_a_tag_of_another_version(root):
    with pytest.raises(ValueError, match="tag"):
        release.validate(root, "v1.2.4")


@pytest.mark.parametrize(
    ("changes", "version", "accepted"),
    [
        ({}, "1.2.3", True),
        ({"labels": [{"name": "autorelease: tagged"}]}, "1.2.3", True),
        (
            {
                "head": {
                    "ref": release.INITIAL_RELEASE_BRANCH,
                    "repo": {"full_name": release.REPOSITORY},
                }
            },
            "0.1.0",
            True,
        ),
        (
            {
                "head": {
                    "ref": release.INITIAL_RELEASE_BRANCH,
                    "repo": {"full_name": release.REPOSITORY},
                }
            },
            "1.2.3",
            False,
        ),
        ({"merged_at": None}, "1.2.3", False),
        ({"merge_commit_sha": "b" * 40}, "1.2.3", False),
        ({"base": {"ref": "develop"}}, "1.2.3", False),
        ({"head": {"ref": "feature", "repo": {"full_name": release.REPOSITORY}}}, "1.2.3", False),
        ({"head": {"ref": release.RELEASE_BRANCH, "repo": None}}, "1.2.3", False),
        (
            {"head": {"ref": release.RELEASE_BRANCH, "repo": {"full_name": "fork/Narwhal"}}},
            "1.2.3",
            False,
        ),
        ({"labels": [{"name": "bug"}]}, "1.2.3", False),
    ],
    ids=[
        "pending",
        "tagged",
        "initial-branch-at-0.1.0",
        "initial-branch-later",
        "unmerged",
        "other-commit",
        "other-base",
        "other-branch",
        "deleted-head",
        "fork",
        "no-autorelease-label",
    ],
)
def test_release_pr_accepts_only_a_merged_release_please_pr(changes, version, accepted):
    assert release.release_pr(merged_pr(**changes), SHA, version) is accepted


@pytest.mark.parametrize(
    "title",
    ["fix: preserve queued requests", "feat(router)!: drop v1 routes", "ci(release): pin cosign"],
)
def test_check_title_accepts_a_conventional_title(title):
    release.check_title(title)


@pytest.mark.parametrize(
    "title", ["Fix queued requests", "fix:no space", "feature: x", "fix(): empty scope", "fix: "]
)
def test_check_title_rejects_another_title(title):
    with pytest.raises(ValueError, match="conventional prefix"):
        release.check_title(title)


def test_candidate_returns_the_version_and_release_pr(root, git):
    git([merged_pr(), merged_pr(number=7, merged_at=None)])

    assert release.candidate(root) == ("1.2.3", 42)


def test_candidate_returns_none_for_a_commit_without_a_release_pr(root, git):
    git([merged_pr(merged_at=None)])

    assert release.candidate(root) is None


def test_candidate_rejects_a_commit_two_release_prs_name(root, git):
    git([merged_pr(), merged_pr(number=43)])

    with pytest.raises(ValueError, match="Multiple release PRs"):
        release.candidate(root)


@pytest.mark.parametrize(
    ("parents", "expected"), [(SHA, ("0.1.0", None)), (f"{SHA} {'b' * 40}", None)]
)
def test_candidate_accepts_a_first_release_root_commit_without_a_pr(
    tree, git, fp, parents, expected
):
    root = tree(metadata("0.1.0"))
    git([])
    fp.register(["git", "rev-parse", "origin/main"], stdout=SHA)
    fp.register(["git", "rev-list", "--parents", "-n", "1", "HEAD"], stdout=parents)

    assert release.candidate(root) == expected


def test_candidate_ref_reads_the_metadata_of_the_commit(fp):
    fp.register(["git", "cat-file", "-t", SHA], stdout="commit\n")
    fp.register(["git", "merge-base", "--is-ancestor", SHA, "origin/main"])
    for name, text in metadata().items():
        fp.register(["git", "show", f"{SHA}:{name}"], stdout=text)
    fp.register(["gh", "api", f"{API}/commits/{SHA}/pulls"], stdout=json.dumps([merged_pr()]))

    assert release.candidate_ref(SHA) == ("1.2.3", 42)


@pytest.mark.parametrize(
    ("sha", "kind", "match"),
    [("HEAD", "", "full commit SHA"), (SHA, "tree", "identify a commit")],
    ids=["ref-name", "tree"],
)
def test_candidate_ref_rejects_a_value_that_names_no_commit(fp, sha, kind, match):
    fp.register(["git", "cat-file", "-t", sha], stdout=kind)

    with pytest.raises(ValueError, match=match):
        release.candidate_ref(sha)


def uploaded(name: str, content: bytes) -> dict:
    """PyPI entry of an uploaded file."""
    return {"filename": name, "digests": {"sha256": hashlib.sha256(content).hexdigest()}}


@pytest.mark.parametrize(
    ("files", "status"),
    [
        ([uploaded(WHEEL, b"wheel"), uploaded(SDIST, b"sdist")], "matching"),
        ([uploaded(WHEEL, b"wheel")], "partial"),
    ],
    ids=["both", "wheel-only"],
)
def test_pypi_status_compares_the_uploaded_files(root, dist, web, files, status):
    web.serve(PYPI, json.dumps({"urls": files}).encode())

    assert release.pypi_status(root, dist) == status


def test_pypi_status_reports_a_version_pypi_lacks(root, dist, web):
    assert release.pypi_status(root, dist) == "missing"


def test_pypi_status_raises_another_http_error(root, dist, web):
    web.serve(PYPI, b"", status=503)

    with pytest.raises(urllib.error.HTTPError, match="503"):
        release.pypi_status(root, dist)


@pytest.mark.parametrize(
    "files",
    [[uploaded(WHEEL, b"other")], [uploaded("narwhal_inference-1.2.3-cp312.whl", b"x")]],
    ids=["other-content", "other-file"],
)
def test_pypi_status_rejects_a_release_with_other_files(root, dist, web, files):
    web.serve(PYPI, json.dumps({"urls": files}).encode())

    with pytest.raises(ValueError, match="different distribution files"):
        release.pypi_status(root, dist)


def test_pypi_status_rejects_a_dist_directory_with_other_files(root, dist, web):
    (dist / "notes.txt").write_text("x")

    with pytest.raises(ValueError, match="exactly the versioned wheel"):
        release.pypi_status(root, dist)


def asset(name: str, content: bytes, number: int) -> dict:
    """GitHub release asset with its digest."""
    return {"id": number, "name": name, "digest": f"sha256:{hashlib.sha256(content).hexdigest()}"}


@pytest.fixture
def publishing(monkeypatch, git, fp):
    """Function that fakes a public repository with a remote tag and existing releases."""
    monkeypatch.setenv("NARWHAL_RELEASES_ENABLED", "true")

    def answer(tag: str = "", releases: list[dict] | None = None) -> None:
        fp.register(["gh", "api", API], stdout=json.dumps({"private": False}))
        git([merged_pr()])
        fp.register(["git", "ls-remote", "origin", fp.any()], stdout=tag)
        fp.register(["gh", "api", f"{API}/git/refs", fp.any()], stdout="{}")
        fp.register(
            ["gh", "api", "--paginate", "--slurp", f"{API}/releases"],
            stdout=json.dumps([releases or []]),
        )

    return answer


def test_publish_tags_the_commit_creates_the_release_and_uploads_both_files(
    root, dist, publishing, fp, capsys
):
    publishing()
    created = {"id": 9, "tag_name": "v1.2.3", "body": NOTES + "\n", "assets": [], "draft": False}
    fp.register(
        ["gh", "api", f"{API}/releases", "--method", "POST", fp.any()], stdout=json.dumps(created)
    )
    fp.register(["gh", "release", "upload", "v1.2.3", fp.any()], occurrences=2)
    assets = [asset(WHEEL, b"wheel", 1), asset(SDIST, b"sdist", 2)]
    fp.register(["gh", "api", f"{API}/releases/9"], stdout=json.dumps(created | {"assets": assets}))
    fp.register(["gh", "pr", "edit", "42", fp.any()])

    release.publish(root, dist)

    assert fp.call_count(["gh", "api", f"{API}/git/refs", fp.any()]) == 1
    assert fp.call_count(["gh", "release", "upload", "v1.2.3", fp.any()]) == 2
    assert tuple(fp.calls[-1][-2:]) == ("--add-label", "autorelease: tagged")
    assert "Published v1.2.3" in capsys.readouterr().out


def test_publish_collapses_changelog_below_highlights(root, dist, publishing, fp):
    highlighted = (
        "# Changelog\n\n## [1.2.3] - 2026-04-02\n\n"
        "### Highlights\n\n- **Headline:** Faster bursts.\n\n"
        "### Fixed\n\n- Keep engines in placement.\n"
    )
    (root / "CHANGELOG.md").write_text(highlighted)
    expected_body = release.github_release_body(release.notes(root, "1.2.3"))
    publishing()
    created = {
        "id": 9,
        "tag_name": "v1.2.3",
        "body": expected_body + "\n",
        "assets": [],
        "draft": False,
    }
    fp.register(
        ["gh", "api", f"{API}/releases", "--method", "POST", fp.any()], stdout=json.dumps(created)
    )
    fp.register(["gh", "release", "upload", "v1.2.3", fp.any()], occurrences=2)
    assets = [asset(WHEEL, b"wheel", 1), asset(SDIST, b"sdist", 2)]
    fp.register(["gh", "api", f"{API}/releases/9"], stdout=json.dumps(created | {"assets": assets}))
    fp.register(["gh", "pr", "edit", "42", fp.any()])

    release.publish(root, dist)

    post_call = next(call for call in fp.calls if f"{API}/releases" in call and "POST" in call)
    assert f"body={expected_body}" in post_call
    assert "<details>\n<summary>Full changelog</summary>" in expected_body


@pytest.mark.parametrize(
    "attached",
    [
        [],
        [
            "narwhal-release-manifest.json",
            "narwhal-release-manifest.json.sigstore.json",
            "narwhal-inference.intoto.jsonl",
        ],
    ],
    ids=["distributions", "attached"],
)
def test_publish_keeps_an_existing_tag_and_release_on_the_commit(
    root, dist, publishing, fp, attached
):
    held = {"id": 9, "tag_name": "v1.2.3", "body": NOTES, "draft": False}
    held["assets"] = [
        asset(WHEEL, b"wheel", 1),
        asset(SDIST, b"sdist", 2),
        *(asset(name, b"{}", 3) for name in attached),
    ]
    publishing(tag=f"{'c' * 40}\trefs/tags/v1.2.3\n{SHA}\trefs/tags/v1.2.3^{{}}\n", releases=[held])
    fp.register(["gh", "api", f"{API}/releases/9"], stdout=json.dumps(held))
    fp.register(["gh", "pr", "edit", "42", fp.any()])

    release.publish(root, dist)

    assert fp.call_count(["gh", "api", f"{API}/git/refs", fp.any()]) == 0
    assert fp.call_count(["gh", "release", "upload", fp.any()]) == 0


@pytest.mark.parametrize(
    ("tag", "held", "match"),
    [
        (f"{'b' * 40}\trefs/tags/v1.2.3\n", None, "different commit"),
        ("", {"body": "other notes", "assets": []}, "notes differ"),
        ("", {"body": NOTES, "assets": [asset(WHEEL, b"other", 1)]}, f"differs: {WHEEL}"),
        ("", {"body": NOTES, "assets": [asset("extra.txt", b"x", 1)]}, "differs: extra.txt"),
    ],
    ids=["tag-elsewhere", "notes", "asset-content", "extra-asset"],
)
def test_publish_refuses_an_existing_tag_or_release_that_differs(
    root, dist, publishing, tag, held, match
):
    publishing(tag=tag, releases=[{"id": 9, "tag_name": "v1.2.3", **held}] if held else None)

    with pytest.raises(ValueError, match=match):
        release.publish(root, dist)


def test_publish_compares_an_asset_without_digest_by_its_download(root, dist, publishing, fp):
    held = {"id": 9, "tag_name": "v1.2.3", "body": NOTES, "assets": [{"id": 1, "name": WHEEL}]}
    publishing(releases=[held])
    fp.register(["gh", "api", f"{API}/releases/assets/1", fp.any()], stdout=b"other")

    with pytest.raises(ValueError, match=f"differs: {WHEEL}"):
        release.publish(root, dist)


def test_publish_refuses_two_releases_with_the_tag(root, dist, publishing):
    held = {"id": 9, "tag_name": "v1.2.3", "body": NOTES, "assets": []}
    publishing(releases=[held, held])

    with pytest.raises(ValueError, match="Duplicate release tag"):
        release.publish(root, dist)


@pytest.mark.parametrize(
    ("enabled", "private", "match"),
    [("false", False, "disabled"), ("true", True, "launch cutover")],
    ids=["disabled", "private-repository"],
)
def test_publish_refuses_without_a_public_enabled_repository(
    root, dist, fp, monkeypatch, enabled, private, match
):
    monkeypatch.setenv("NARWHAL_RELEASES_ENABLED", enabled)
    fp.register(["gh", "api", API], stdout=json.dumps({"private": private}))

    with pytest.raises(ValueError, match=match):
        release.publish(root, dist)


def test_main_check_prints_the_agreed_version(root, argv, monkeypatch, capsys):
    monkeypatch.chdir(root)
    argv("check")

    release.main()

    assert "1.2.3" in capsys.readouterr().out


def test_main_check_release_exits_with_the_disagreement(root, argv, monkeypatch):
    (root / ".release-please-manifest.json").write_text('{".": "1.2.2"}')
    monkeypatch.chdir(root)
    argv("check", "--release")

    with pytest.raises(SystemExit, match="manifest and package"):
        release.main()


def test_main_changelog_compiles_fragments_for_the_version(tree, argv, monkeypatch, capsys):
    root = towncrier_tree(
        tree,
        version="1.2.3",
        extra={"changelog.d/12.fixed.md": "Keep queued requests.\n"},
    )
    monkeypatch.chdir(root)
    argv("changelog", "--date", "2026-12-10")

    release.main()

    assert release.validate(root) == "1.2.3"
    assert "## [1.2.3] - 2026-12-10" in (root / "CHANGELOG.md").read_text()
    assert "1.2.3" in capsys.readouterr().out


def test_main_title_checks_the_pr_title_variable(argv, monkeypatch):
    monkeypatch.setenv("PR_TITLE", "Update things")
    argv("title")

    with pytest.raises(SystemExit, match="conventional prefix"):
        release.main()


@pytest.mark.parametrize(
    ("prs", "expected"),
    [([merged_pr()], f"release=true\nversion=1.2.3\nsha={SHA}\n"), ([], "release=false\n")],
    ids=["release", "no-release"],
)
def test_main_candidate_writes_the_workflow_outputs(
    root, git, argv, monkeypatch, tmp_path, prs, expected
):
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.chdir(root)
    git(prs)
    argv("candidate")

    release.main()

    assert output.read_text() == expected


def test_main_pypi_status_writes_the_status_output(root, dist, web, argv, monkeypatch, tmp_path):
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.chdir(root)
    argv("pypi-status", "--dist", str(dist))

    release.main()

    assert output.read_text() == "status=missing\n"


def test_main_check_distributions_accepts_files_that_pypi_and_the_release_hold(
    root, dist, web, fp, argv, monkeypatch, capsys
):
    held = [asset("narwhal-release-manifest.json", b"manifest", 1), asset(WHEEL, b"wheel", 2)]
    fp.register(
        ["gh", "api", "--paginate", "--slurp", f"{API}/releases"],
        stdout=json.dumps([[{"tag_name": "v1.2.3", "assets": held}]]),
    )
    monkeypatch.chdir(root)
    argv("check-distributions", "--dist", str(dist))

    release.main()

    assert web.requested == [PYPI]
    assert "holds other distribution files" in capsys.readouterr().out


def test_check_distributions_accepts_a_version_neither_pypi_nor_github_holds(root, dist, web, fp):
    fp.register(["gh", "api", "--paginate", "--slurp", f"{API}/releases"], stdout="[[]]")

    release.check_distributions(root, dist)


def test_check_distributions_refuses_a_file_the_release_holds_with_other_bytes(root, dist, web, fp):
    fp.register(
        ["gh", "api", "--paginate", "--slurp", f"{API}/releases"],
        stdout=json.dumps([[{"tag_name": "v1.2.3", "assets": [asset(WHEEL, b"other", 1)]}]]),
    )

    with pytest.raises(ValueError, match=f"asset differs: {WHEEL}"):
        release.check_distributions(root, dist)


def test_check_distributions_refuses_files_pypi_holds_with_other_bytes(root, dist, web):
    web.serve(PYPI, json.dumps({"urls": [uploaded(WHEEL, b"other")]}).encode())

    with pytest.raises(ValueError, match="different distribution files"):
        release.check_distributions(root, dist)
