"""Tests for the build inputs that the image Dockerfiles pin and the context they exclude."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILES = ("Dockerfile", "deploy/vllm-gguf/Dockerfile")
DIGEST = r"@sha256:[0-9a-f]{64}"


def text(name: str) -> str:
    """Text of a repository file that a source distribution does not contain."""
    path = ROOT / name
    if not path.exists():
        pytest.skip(f"{name} is in the repository, not the source distribution")
    return path.read_text()


def instructions(dockerfile: str, name: str) -> list[str]:
    """Arguments of each instruction of a name, with continuation lines joined."""
    joined = re.sub(r"\\[ \t]*\n", " ", dockerfile)
    return re.findall(rf"(?im)^[ \t]*{name}\s+(.+)$", joined)


@pytest.mark.parametrize("name", DOCKERFILES)
def test_every_base_image_is_pinned_by_digest(name):
    bases = [line.split()[0] for line in instructions(text(name), "FROM")]

    assert bases
    for base in bases:
        assert re.search(DIGEST + "$", base), base


def test_every_stage_of_the_images_builds_from_one_base():
    bases = {line.split()[0] for line in instructions(text("Dockerfile"), "FROM")}

    assert len(bases) == 1


@pytest.mark.parametrize("name", DOCKERFILES)
def test_every_download_is_checked_against_a_sha256(name):
    dockerfile = text(name)

    for added in instructions(dockerfile, "ADD"):
        if re.search(r"\b(https?|git|ssh)://|\bgit@", added):
            assert re.match(r"--checksum=sha256:[0-9a-f]{64}\s", added), added
    for run in instructions(dockerfile, "RUN"):
        if re.search(r"\b(curl|wget)\b", run):
            assert "sha256sum" in run, run


@pytest.mark.parametrize("name", DOCKERFILES)
def test_every_copy_from_another_image_names_a_stage_of_the_file(name):
    dockerfile = text(name)
    stages = {
        line.split()[-1] for line in instructions(dockerfile, "FROM") if " as " in line.lower()
    }

    for copied in instructions(dockerfile, "COPY"):
        source = re.search(r"--from=(\S+)", copied)
        if source:
            assert source[1] in stages, copied


def test_the_build_context_excludes_private_and_local_files():
    lines = text(".dockerignore").split()
    ignored = set(lines)
    restored = {line[1:] for line in lines if line.startswith("!")}

    assert all("example" in path or path.endswith("fleet.stub.json") for path in restored)

    assert {
        ".git",
        ".venv",
        ".env",
        ".env.*",
        "runs",
        "local",
        "AGENTS.md",
        "**/engine.env",
        "config/fleet.json",
        "config/*.secrets",
        "config/*-secrets.*",
        "config/deployment.env",
        "config/helm/",
        "config/*.known_hosts",
        ".narwhal",
        "narwhal-fleet.yaml",
        "narwhal-fleet-secrets.yaml",
        "ssh.known_hosts",
    } <= ignored
