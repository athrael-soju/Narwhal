"""Tests for the weekly move of each pinned image to its tag's current digest."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from narwhal.observability.stack.start import services
from tools.maintenance import chart_e2e, refresh_digests, release_dry_run

ROOT = Path(__file__).resolve().parents[2]
OLD = "1" * 64
STAY = "2" * 64
NEW = "3" * 64
# values.yaml, pins.py and e2e.py contain copies of one haproxy pin, e2e.py by digest alone.
FILES = {
    "values.yaml": f'haproxy: "haproxy:3.4-alpine@sha256:{OLD}"\n',
    "pins.py": f'IMAGE = (\n    "haproxy:3.4-alpine"\n    "@sha256:{OLD}"\n)\n',
    "e2e.py": f'COPY = "docker.io/library/haproxy@sha256:{OLD}"\n',
    "compose.yml": f"image: prom/prometheus:v3.16.0@sha256:{STAY}\n",
    "tests/golden.json": f'"haproxy:3.4-alpine@sha256:{OLD}"\n',
}
CURRENT = {"haproxy:3.4-alpine": f"sha256:{NEW}", "prom/prometheus:v3.16.0": f"sha256:{STAY}"}


@pytest.fixture
def repository(tree) -> Path:
    """Git repository whose tracked files pin images by tag and digest."""
    root = tree(FILES)
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-q", str(root)], check=True, env=env)
    subprocess.run(["git", "add", "."], cwd=root, check=True, env=env)
    return root


def test_a_moved_tag_updates_every_copy_of_its_digest(repository):
    outcome = refresh_digests.refresh(repository, CURRENT.__getitem__)

    assert outcome.moved == {"haproxy:3.4-alpine": (f"sha256:{OLD}", f"sha256:{NEW}")}
    assert outcome.files == {"values.yaml", "pins.py", "e2e.py"}
    for name in ("values.yaml", "pins.py", "e2e.py"):
        text = (repository / name).read_text()
        assert NEW in text, name
        assert OLD not in text, name
    assert STAY in (repository / "compose.yml").read_text()
    assert OLD in (repository / "tests/golden.json").read_text()
    assert outcome.digest_only == {"docker.io/library/haproxy"}
    assert "- [x] Run CI" in refresh_digests.summary(outcome)


def test_a_digest_only_copy_moves_with_its_tag_pin(repository):
    refresh_digests.refresh(repository, CURRENT.__getitem__)

    assert (repository / "e2e.py").read_text() == (
        f'COPY = "docker.io/library/haproxy@sha256:{NEW}"\n'
    )


def test_a_registry_failure_leaves_the_pin_and_is_reported(repository):
    def resolve(reference: str) -> str:
        if reference.startswith("haproxy"):
            raise subprocess.CalledProcessError(1, ["docker"], stderr="denied")
        return f"sha256:{STAY}"

    outcome = refresh_digests.refresh(repository, resolve)

    assert outcome.moved == {}
    assert "haproxy:3.4-alpine" in outcome.failed
    assert OLD in (repository / "values.yaml").read_text()
    assert "haproxy:3.4-alpine" in refresh_digests.summary(outcome)


@pytest.mark.parametrize(
    "answer",
    ["latest", "sha256:abc", f"sha512:{NEW}", f"sha256:{NEW}\n"],
    ids=["tag", "short", "sha512", "trailing-newline"],
)
def test_a_registry_answer_that_is_not_a_digest_leaves_the_pin(repository, answer):
    outcome = refresh_digests.refresh(repository, lambda reference: answer)

    assert outcome.moved == {}
    assert "not a sha256 digest" in outcome.failed["haproxy:3.4-alpine"]
    assert OLD in (repository / "values.yaml").read_text()


def test_the_repository_pins_are_found():
    found = {
        reference
        for name in refresh_digests.tracked(ROOT)
        if (text := refresh_digests.read(ROOT / name)) is not None
        for reference, _ in refresh_digests.pins(text)
    }

    for image in (
        services.PROMETHEUS_IMAGE,
        services.GRAFANA_IMAGE,
        services.RENDERER_IMAGE,
        chart_e2e.NODE_IMAGE,
        release_dry_run.REGISTRY_IMAGE,
    ):
        assert image.split("@")[0] in found
    # A source distribution contains no Dockerfile.
    if (ROOT / "Dockerfile").exists():
        assert "python:3.15-slim-trixie" in found
