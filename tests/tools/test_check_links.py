"""Tests for the dangling link check of the Markdown pages."""

from __future__ import annotations

import pytest

from tools.maintenance import check_links
from tools.maintenance.check_links import anchors, dangling

TARGET = "# Target\n\n## Section two\n\ntext\n"
CANONICAL = "https://github.com/narwhal-inference/Narwhal"
SITE = "https://docs.narwhal-inference.com"


@pytest.fixture
def check(tree):
    """Function that returns the dangling links of one page beside a target page."""

    def run(page: str) -> list[str]:
        root = tree(
            {
                "page.md": page,
                "target.md": TARGET,
                "dir/file.txt": "x",
                "docs/index.md": TARGET,
                "docs/guide/page.md": TARGET,
            }
        )
        return dangling([root / "page.md"], root)

    return run


@pytest.mark.parametrize(
    "link",
    [
        "[t](target.md)",
        "[t](target.md#section-two)",
        "[t](#local)",
        "[t](dir/)",
        "[t](dir/file.txt#anything)",
        '[t](target.md "title")',
        "[![badge](dir/file.txt)](target.md)",
        '<a href="target.md#target">t</a>',
        "<img src='dir/file.txt'>",
        f"[t]({CANONICAL}/blob/main/target.md#section-two)",
        "[t](https://GitHub.com/narwhal-inference/Narwhal/tree/main/dir)",
        f"[t]({CANONICAL}/issues/1)",
        f"[t]({SITE}/)",
        f"[t]({SITE}/guide/page/#section-two)",
        "[t](https://github.com/other/repo/blob/main/gone.md)",
        "[t](https://example.com/gone.md)",
        "```\n[t](gone.md)\n```",
        "~~~~\n```\n~~~\n[t](gone.md)\n~~~~",
    ],
    ids=[
        "path",
        "heading",
        "own-heading",
        "directory",
        "fragment-on-other-file",
        "title",
        "image-link",
        "html-href",
        "html-src",
        "canonical-blob",
        "canonical-tree",
        "canonical-issue",
        "docs-site-root",
        "docs-site-page-and-anchor",
        "other-repository",
        "external",
        "fenced",
        "nested-fence",
    ],
)
def test_dangling_accepts_a_link_that_resolves_or_leaves_the_repository(check, link):
    assert check(f"## Local\n\n{link}\n") == []


@pytest.mark.parametrize(
    ("link", "problem"),
    [
        ("[t](gone.md)", "missing path"),
        ("[t](target.md#gone)", "missing anchor"),
        ("[t](#gone)", "missing anchor"),
        ("[![badge](dir/file.txt)](gone.md)", "missing path"),
        ('<a href="gone.html">t</a>', "missing path"),
        ('<img src="gone.png">', "missing path"),
        (f"[t]({CANONICAL}/blob/main/gone.md)", "missing path"),
        (f"[t]({CANONICAL}/blob/main/target.md#gone)", "missing anchor"),
        (f"[t]({SITE}/gone/)", "missing path"),
        (f"[t]({SITE}/guide/page/#gone)", "missing anchor"),
    ],
    ids=[
        "path",
        "anchor",
        "own-anchor",
        "image-link",
        "html-href",
        "html-src",
        "canonical-path",
        "canonical-anchor",
        "docs-site-path",
        "docs-site-anchor",
    ],
)
def test_dangling_reports_the_page_link_and_problem(check, tree, link, problem):
    found = check(f"text {link}\n")

    assert len(found) == 1
    assert str(tree({}) / "page.md") in found[0]
    assert problem in found[0]


@pytest.mark.parametrize(
    ("heading", "anchor"),
    [
        ("## Hello, World!", "hello-world"),
        ("### `make check` target", "make-check-target"),
        ("## Closed heading ##", "closed-heading"),
        ("## [Linked](x.md) title", "linked-title"),
        ("## <b>Bold</b> &amp; plain", "bold--plain"),
        ("## snake_case and dash-ed", "snake_case-and-dash-ed"),
        ("Setext title\n============", "setext-title"),
        ("Setext two\n---", "setext-two"),
        ('<a id="custom"></a>', "custom"),
        ("<span name='named'></span>", "named"),
    ],
)
def test_anchors_derives_github_heading_slugs_and_html_ids(heading, anchor):
    assert anchor in anchors(f"{heading}\n")


def test_anchors_numbers_repeated_headings():
    assert {"notes", "notes-1", "notes-2"} <= anchors("## Notes\n## Notes\n## Notes\n")


def test_anchors_ignores_a_rule_after_a_blank_line():
    assert anchors("text\n\n---\n") == set()


def test_main_prints_each_dangling_link_and_fails(fp, tree, argv, capsys):
    argv()
    root = tree({"page.md": "[t](gone.md)\n", "ok.md": "[t](page.md)\n"})
    fp.register(["git", "-C", fp.any(), "ls-files", "--", "*.md"], stdout=f"{root}/page.md\n")

    status = check_links.main()

    out, err = capsys.readouterr()
    assert status == 1
    assert "gone.md (missing path)" in out
    assert "1 dangling" in err


def test_main_passes_when_every_tracked_page_resolves(fp, tree, argv):
    root = tree({"ok.md": "[t](ok.md)\n"})
    fp.register(["git", "-C", fp.any(), "ls-files", "--", "*.md"], stdout=f"{root}/ok.md\n")
    argv()

    assert check_links.main() == 0
