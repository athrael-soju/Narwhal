"""Tests for the fuzz target of the completion body parser, run without Atheris."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from fastapi.responses import JSONResponse

from narwhal.serving import app
from tools.fuzzing import completion_body
from tools.maintenance import install_pinned

ROOT = Path(__file__).resolve().parents[2]
SEEDS = ROOT / "tools" / "fuzzing" / "seeds" / "completion_body"


@pytest.mark.parametrize("seed", sorted(SEEDS.iterdir()), ids=lambda path: path.name)
def test_each_seed_is_accepted_or_refused(seed):
    completion_body.check(seed.read_bytes())


@pytest.mark.parametrize("body", [b"", b"[]", b'{"prompt": 1}', b"\xff\xfe\x00"])
def test_a_refused_body_passes(body):
    completion_body.check(body)


@pytest.mark.parametrize("seed", ["nan.json", "surrogate.json"])
def test_a_body_the_router_cannot_encode_fails(monkeypatch, seed):
    monkeypatch.setattr(app, "parsed_json", json.loads)

    with pytest.raises(completion_body.UnexpectedOutcome, match="raised"):
        completion_body.check((SEEDS / seed).read_bytes())


def test_a_parser_exception_fails(monkeypatch):
    def broken(*args: object) -> None:
        raise KeyError("prompt")

    monkeypatch.setattr(app, "completion_body_error", broken)

    with pytest.raises(completion_body.UnexpectedOutcome, match="raised KeyError"):
        completion_body.check(b'{"prompt": "hi"}')


def test_a_refusal_without_a_4xx_status_fails(monkeypatch):
    monkeypatch.setattr(
        app, "_invalid_refusal", lambda *args: JSONResponse({"error": {}}, status_code=500)
    )

    with pytest.raises(completion_body.UnexpectedOutcome, match="answered 500"):
        completion_body.check(b"[]")


def test_neither_setup_nor_the_module_import_needs_atheris():
    tree = ast.parse(Path(completion_body.__file__).read_text())
    imported = [
        alias.name for node in tree.body if isinstance(node, ast.Import) for alias in node.names
    ]
    requirements = install_pinned.project_requirements(ROOT, ["dev", "docs"])

    assert "atheris" not in imported
    assert not [item for item in requirements if item.lower().startswith("atheris")]


def test_a_fuzzer_without_backends_fails(monkeypatch):
    monkeypatch.setattr(completion_body.backends, "names", list)

    with pytest.raises(RuntimeError, match="no backend"):
        completion_body.check(b"{}")
