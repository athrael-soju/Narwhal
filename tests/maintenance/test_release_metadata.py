"""Keep package and citation versions aligned for release preparation."""

import hashlib
import io
import json
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from tools.maintenance.release import (
    INITIAL_RELEASE_BRANCH,
    RELEASE_BRANCH,
    REPOSITORY,
    api,
    candidate,
    candidate_ref,
    check_distributions,
    pypi_status,
    release_by_tag,
    release_pr,
    version,
)


class ReleaseMetadataTests(unittest.TestCase):
    def test_pypi_status_accepts_only_identical_distributions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dist = root / "dist"
            dist.mkdir()
            wheel = dist / "narwhal_inference-0.3.0-py3-none-any.whl"
            source = dist / "narwhal_inference-0.3.0.tar.gz"
            wheel.write_bytes(b"wheel")
            source.write_bytes(b"source")
            files = [
                {
                    "filename": path.name,
                    "digests": {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()},
                }
                for path in (wheel, source)
            ]
            with mock.patch("tools.maintenance.release.validate", return_value="0.3.0"):
                with mock.patch(
                    "tools.maintenance.release.urllib.request.urlopen",
                    return_value=io.BytesIO(json.dumps({"urls": files}).encode()),
                ):
                    self.assertEqual(pypi_status(root, dist), "matching")
                with mock.patch(
                    "tools.maintenance.release.urllib.request.urlopen",
                    return_value=io.BytesIO(json.dumps({"urls": files[:1]}).encode()),
                ):
                    self.assertEqual(pypi_status(root, dist), "partial")
                files[0]["digests"]["sha256"] = "0" * 64
                with (
                    mock.patch(
                        "tools.maintenance.release.urllib.request.urlopen",
                        return_value=io.BytesIO(json.dumps({"urls": files}).encode()),
                    ),
                    self.assertRaisesRegex(ValueError, "different distribution files"),
                ):
                    pypi_status(root, dist)

    def test_pypi_status_allows_a_new_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dist = root / "dist"
            dist.mkdir()
            for name in (
                "narwhal_inference-0.3.0-py3-none-any.whl",
                "narwhal_inference-0.3.0.tar.gz",
            ):
                (dist / name).write_bytes(b"artifact")
            missing = urllib.error.HTTPError("https://pypi.org/", 404, "Not Found", {}, None)
            with (
                mock.patch("tools.maintenance.release.validate", return_value="0.3.0"),
                mock.patch("tools.maintenance.release.urllib.request.urlopen", side_effect=missing),
            ):
                self.assertEqual(pypi_status(root, dist), "missing")

    def test_check_distributions_refuses_files_a_release_holds_with_other_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dist = root / "dist"
            dist.mkdir()
            wheel = dist / "narwhal_inference-0.3.0-py3-none-any.whl"
            wheel.write_bytes(b"wheel")
            (dist / "narwhal_inference-0.3.0.tar.gz").write_bytes(b"source")
            digest = f"sha256:{hashlib.sha256(b'wheel').hexdigest()}"
            manifest = {"name": "narwhal-release-manifest.json", "digest": "sha256:" + "1" * 64}
            held = {"assets": [manifest, {"name": wheel.name, "digest": digest}]}
            with (
                mock.patch("tools.maintenance.release.validate", return_value="0.3.0"),
                mock.patch("tools.maintenance.release.pypi_status", return_value="missing") as pypi,
                mock.patch("tools.maintenance.release.release_by_tag", return_value=held) as tag,
            ):
                check_distributions(root, dist)
                pypi.assert_called_once_with(root, dist)
                tag.assert_called_once_with("v0.3.0")
                held["assets"][1]["digest"] = "sha256:" + "0" * 64
                with self.assertRaisesRegex(ValueError, f"asset differs: {wheel.name}"):
                    check_distributions(root, dist)
                tag.return_value = None
                check_distributions(root, dist)
                pypi.side_effect = ValueError("PyPI version 0.3.0 contains different files")
                with self.assertRaisesRegex(ValueError, "different files"):
                    check_distributions(root, dist)

    def test_published_release_is_found_in_release_list(self):
        published = {"tag_name": "v0.1.0", "draft": False, "assets": []}
        with mock.patch(
            "tools.maintenance.release.command",
            return_value='[[{"tag_name": "v0.1.0", "draft": false, "assets": []}]]',
        ):
            self.assertEqual(release_by_tag("v0.1.0"), published)

    def test_history_clean_first_release_is_candidate(self):
        def git(*args):
            if args == ("git", "rev-parse", "HEAD"):
                return "root-sha"
            if args == ("git", "rev-parse", "origin/main"):
                return "root-sha"
            if args == ("git", "rev-list", "--parents", "-n", "1", "HEAD"):
                return "root-sha"
            return ""

        with (
            mock.patch("tools.maintenance.release.command", side_effect=git),
            mock.patch("tools.maintenance.release.api", return_value=[]),
            mock.patch("tools.maintenance.release.version", return_value="0.1.0"),
            mock.patch("tools.maintenance.release.validate", return_value="0.1.0"),
        ):
            self.assertEqual(candidate(Path(".")), ("0.1.0", None))

    def test_dispatch_candidate_validates_merged_commit_before_checkout(self):
        sha = "a" * 40
        files = {
            "pyproject.toml": '[project]\nversion = "0.3.0"\n',
            "CITATION.cff": 'version: "0.3.0"\n',
            ".release-please-manifest.json": '{".": "0.3.0"}',
            "CHANGELOG.md": "## 0.3.0\n\nRelease notes.\n",
        }
        pr = {
            "number": 46,
            "merged_at": "2026-09-24T00:00:00Z",
            "merge_commit_sha": sha,
            "base": {"ref": "main"},
            "head": {"ref": RELEASE_BRANCH, "repo": {"full_name": REPOSITORY}},
            "labels": [{"name": "autorelease: pending"}],
        }

        def git(*args):
            if args == ("git", "cat-file", "-t", sha):
                return "commit"
            if args == ("git", "merge-base", "--is-ancestor", sha, "origin/main"):
                return ""
            if args[:2] == ("git", "show"):
                return files[args[2].split(":", 1)[1]]
            self.fail(f"Unexpected command: {args}")

        with (
            mock.patch("tools.maintenance.release.command", side_effect=git) as command,
            mock.patch("tools.maintenance.release.api", return_value=[pr]),
        ):
            self.assertEqual(candidate_ref(sha), ("0.3.0", 46))
        self.assertIn(
            mock.call("git", "merge-base", "--is-ancestor", sha, "origin/main"),
            command.call_args_list,
        )

    def test_dispatch_candidate_rejects_unmerged_commit_before_reading_files(self):
        sha = "b" * 40

        def git(*args):
            if args == ("git", "cat-file", "-t", sha):
                return "commit"
            if args == ("git", "merge-base", "--is-ancestor", sha, "origin/main"):
                raise subprocess.CalledProcessError(1, args)
            self.fail(f"Unexpected command: {args}")

        with (
            mock.patch("tools.maintenance.release.command", side_effect=git),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            candidate_ref(sha)

    def test_dispatch_candidate_requires_full_sha_before_git_access(self):
        with (
            mock.patch("tools.maintenance.release.command") as command,
            self.assertRaisesRegex(ValueError, "full commit SHA"),
        ):
            candidate_ref("feature/unreviewed")
        command.assert_not_called()

    def test_repository_api_uses_endpoint_without_trailing_slash(self):
        with mock.patch(
            "tools.maintenance.release.command", return_value='{"private": false}'
        ) as command:
            self.assertEqual(api(""), {"private": False})
        command.assert_called_once_with("gh", "api", f"repos/{REPOSITORY}")

    def test_version_uses_package_and_citation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pyproject.toml").write_text('[project]\nversion = "0.1.0"\n')
            (root / "CITATION.cff").write_text('version: "0.1.0"\n')
            self.assertEqual(version(root), "0.1.0")

    def test_citation_mismatch_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pyproject.toml").write_text('[project]\nversion = "0.1.0"\n')
            (root / "CITATION.cff").write_text('version: "0.2.0"\n')
            with self.assertRaisesRegex(ValueError, "Package and citation versions disagree"):
                version(root)

    def test_first_release_pr_requires_its_branch_and_pending_label(self):
        pr = {
            "merged_at": "2026-09-21T00:00:00Z",
            "merge_commit_sha": "release-sha",
            "base": {"ref": "main"},
            "head": {"ref": INITIAL_RELEASE_BRANCH, "repo": {"full_name": REPOSITORY}},
            "labels": [{"name": "autorelease: pending"}],
        }
        self.assertTrue(release_pr(pr, "release-sha", "0.1.0"))
        self.assertFalse(release_pr(pr, "release-sha", "0.2.0"))
        self.assertFalse(release_pr(pr, "other-sha", "0.1.0"))
        pr["labels"] = []
        self.assertFalse(release_pr(pr, "release-sha", "0.1.0"))

    def test_later_releases_keep_the_release_please_branch(self):
        pr = {
            "merged_at": "2026-09-21T00:00:00Z",
            "merge_commit_sha": "release-sha",
            "base": {"ref": "main"},
            "head": {"ref": RELEASE_BRANCH, "repo": {"full_name": REPOSITORY}},
            "labels": [{"name": "autorelease: pending"}],
        }
        self.assertTrue(release_pr(pr, "release-sha", "0.2.0"))
        pr["head"]["ref"] = "feature/other-work"
        self.assertFalse(release_pr(pr, "release-sha", "0.2.0"))
