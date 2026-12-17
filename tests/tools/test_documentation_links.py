"""Tests that the documentation links in the code and the site redirects name pages under docs/."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import pytest
import yaml

from narwhal import cli_support
from narwhal.command import build_parser
from narwhal.deployment.capacity import fabric
from narwhal.deployment.host_http import RESTART_WAVE
from narwhal.deployment.kubernetes.graph import KUBERNETES_GRAPH
from narwhal.deployment.pipeline.deploy_graph import DEPLOY_GRAPH
from narwhal.deployment.pipeline.runner.run import GRAPH_CHANGES
from narwhal.deployment.spec import deploy_init, inputs, release_manifest
from narwhal.deployment.ssh.target.routers import WITNESS_PORT
from narwhal.dev import target as local_target
from narwhal.dev.graph import DIRECT_GRAPH, LAUNCHED_GRAPH
from narwhal.fleet.actions import READMIT_WAVE
from narwhal.profiling.probe.drain import DRAIN_PAGE
from tools.maintenance.check_links import anchors, prose

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
SITE = cli_support.SITE
URL = re.compile(re.escape(SITE) + r"[A-Za-z0-9_./#-]*")
SCANNED = ("src/narwhal", "tools", "deploy", "config", ".devcontainer", "changelog.d")
SCANNED_FILES = ("README.md", "CONTRIBUTING.md", "DEVELOPMENT.md", "CHANGELOG.md")
SUFFIXES = {".py", ".md", ".yaml", ".yml", ".json", ".txt", ".tpl", ""}

GRAPHS = {
    "ssh": DEPLOY_GRAPH,
    "kubernetes": KUBERNETES_GRAPH,
    "local-launched": LAUNCHED_GRAPH,
    "local-direct": DIRECT_GRAPH,
}
PAGES = {
    "fabric below budget": fabric.BELOW_BUDGET,
    "graph changes": GRAPH_CHANGES,
    "witness port": WITNESS_PORT,
}
URLS = {
    "fleet file": deploy_init.FLEET_PAGE,
    "local fleet file": local_target.FLEET_PAGE,
    "cosign": release_manifest.PREREQUISITES,
    "signature": release_manifest.SIGNATURE_PAGE,
    "download": release_manifest.DOWNLOAD_PAGE,
    "restart wave": RESTART_WAVE,
    "readmit wave": READMIT_WAVE,
    "drain": DRAIN_PAGE,
}


def resolved(page: str) -> tuple[Path, str]:
    """Markdown file and anchor of a link to a page under docs/."""
    path, _, anchor = page.partition("#")
    return DOCS / path, anchor


def served(url: str) -> tuple[Path, str]:
    """Markdown file and anchor of a page URL on the documentation site."""
    path, _, anchor = url.removeprefix(SITE).partition("#")
    path = path.strip("/")
    page = DOCS / f"{path}.md"
    return (page if path and page.is_file() else DOCS / path / "index.md"), anchor


def problem(page: Path, anchor: str) -> str | None:
    """Why a page and anchor do not exist, or None when both do."""
    if not page.is_file():
        return f"no page {page.relative_to(ROOT)}"
    if anchor and anchor not in anchors(prose(page.read_text(encoding="utf-8"))):
        return f"no heading #{anchor} in {page.relative_to(ROOT)}"
    return None


def epilogs(parser: argparse.ArgumentParser, name: str = "narwhal") -> dict[str, str]:
    """Epilog of a parser and of each of its subparsers, by command name."""
    found = {name: parser.epilog or ""}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child, sub in action.choices.items():
                found |= epilogs(sub, f"{name} {child}")
    return found


def nav_pages(entries: list[object]) -> list[str]:
    """Page paths of a navigation list of mkdocs.yml."""
    found = []
    for entry in entries:
        values = entry.values() if isinstance(entry, dict) else [entry]
        for value in values:
            found += nav_pages(value) if isinstance(value, list) else [str(value)]
    return found


SITE_CONFIG = yaml.safe_load((ROOT / "mkdocs.yml").read_text(encoding="utf-8"))
[REDIRECTS] = [
    plugin["redirects"]["redirect_maps"]
    for plugin in SITE_CONFIG["plugins"]
    if isinstance(plugin, dict) and "redirects" in plugin
]


def scanned_urls() -> list[tuple[str, str]]:
    """Documentation site URLs written in the source, deploy and repository files."""
    files = [ROOT / name for name in SCANNED_FILES]
    for directory in SCANNED:
        files += [
            path
            for path in sorted((ROOT / directory).rglob("*"))
            if path.is_file()
            and path.suffix in SUFFIXES
            and "__pycache__" not in path.parts
            and not any(part.endswith(".egg-info") for part in path.parts)
        ]
    return [
        (f"{path.relative_to(ROOT)}: {url}", url)
        for path in files
        for url in URL.findall(path.read_text(encoding="utf-8", errors="replace"))
    ]


@pytest.mark.parametrize(
    ("graph", "stage"),
    [(graph, stage) for graph in GRAPHS.values() for stage in graph.stages.values()],
    ids=[f"{name}-{stage}" for name, graph in GRAPHS.items() for stage in graph.stages],
)
def test_every_stage_recovery_page_names_a_page_and_heading(graph, stage):
    assert problem(*resolved(stage.page)) is None


@pytest.mark.parametrize("page", PAGES.values(), ids=list(PAGES))
def test_every_page_constant_names_a_page_and_heading(page):
    assert problem(*resolved(page)) is None


@pytest.mark.parametrize("url", URLS.values(), ids=list(URLS))
def test_every_url_constant_names_a_page_and_heading(url):
    assert problem(*served(url)) is None


@pytest.mark.parametrize(
    "page", [*PAGES.values(), *(stage.page for stage in DEPLOY_GRAPH.stages.values())]
)
def test_the_recovery_url_of_a_page_is_its_site_url(page):
    assert served(inputs.recovery_url(page)) == resolved(page)


@pytest.mark.parametrize(
    ("command", "page"),
    [
        ("narwhal", "reference/cli/narwhal.md"),
        ("narwhal deploy", "reference/cli/deploy.md"),
        ("narwhal fleet", "reference/cli/fleet.md"),
        ("narwhal dev", "reference/cli/dev.md"),
    ],
)
def test_each_command_group_names_its_cli_reference_page(command, page):
    epilog = epilogs(build_parser())[command]
    [line] = [line for line in epilog.splitlines() if line.startswith("Documentation: ")]
    url = line.removeprefix("Documentation: ")

    assert served(url) == (DOCS / page, "")
    assert problem(*served(url)) is None


def test_every_site_url_in_the_repository_names_a_page_and_heading():
    found = scanned_urls()

    assert found
    assert [f"{where} ({why})" for where, url in found if (why := problem(*served(url)))] == []


@pytest.mark.parametrize(("old", "new"), sorted(REDIRECTS.items()), ids=sorted(REDIRECTS))
def test_every_redirect_leaves_a_removed_page_for_a_page_in_the_nav(old, new):
    assert old not in {page.relative_to(DOCS).as_posix() for page in DOCS.rglob("*.md")}
    assert (DOCS / new).is_file()
    assert new in nav_pages(SITE_CONFIG["nav"])
