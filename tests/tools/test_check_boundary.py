"""Tests for the engine, import and standalone module boundaries of the narwhal package."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.maintenance.check_boundary import STANDALONE, main, violations


@pytest.fixture
def package(tmp_path):
    """Function that writes a narwhal package with the standalone modules and the given modules."""

    def write(modules: dict[str, str]) -> Path:
        source = tmp_path / "narwhal"
        for relative, text in (dict.fromkeys(STANDALONE, "") | modules).items():
            path = source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return source

    return write


@pytest.mark.parametrize(
    "modules",
    [
        {},
        {"serving/a.py": "# the vllm engine\nfrom narwhal.backends import load\n"},
        {"backends/vllm/a.py": "NIXL = 'kv_transfer_params'\n"},
        {"runtime/a.py": "import typing\nif typing.TYPE_CHECKING:\n    import narwhal.serving\n"},
        {"runtime/state.py": "from narwhal.serving.router.membership import Membership\n"},
        {"scheduling/control.py": "def build():\n    import narwhal.serving.router\n"},
        {"backends/vllm/inspections.py": "import json\n\ndef run():\n    from os import path\n"},
        {
            "profiling/probe/engine.py": "class Probe:\n    pass\nLIMIT: int = 1\n",
            "deployment/b.py": "from narwhal.profiling.probe.engine import LIMIT, Probe\n",
        },
    ],
    ids=[
        "empty",
        "term-in-comment",
        "inside-backends",
        "type-only",
        "allowed-pair",
        "call-time-import",
        "standalone-stdlib",
        "defined-names",
    ],
)
def test_violations_accepts_code_inside_the_boundaries(package, modules):
    assert violations(package(modules)) == []


@pytest.mark.parametrize(
    ("modules", "expected"),
    [
        ({"serving/a.py": "ENGINE = 'sglang'\n"}, "narwhal/serving/a.py: engine-specific"),
        ({"serving/a.py": "LlamaModel = 1\n"}, "narwhal/serving/a.py: engine-specific"),
        (
            {"serving/a.py": "from narwhal.backends.vllm import x\n"},
            "serving/a.py: engine-specific",
        ),
        (
            {"diagnostics/a.py": "import narwhal.runtime.state\n"},
            "narwhal.diagnostics.a imports narwhal.runtime.state",
        ),
        (
            {"runtime/a.py": "from ..serving import policy\n"},
            "narwhal.runtime.a imports narwhal.serving",
        ),
        (
            {"runtime/a.py": "def f():\n    from narwhal.serving import app\n"},
            "narwhal.runtime.a imports narwhal.serving",
        ),
        (
            {
                "scheduling/control.py": "from narwhal import helpers\n",
                "helpers.py": "import narwhal.serving.router\n",
                "serving/router.py": "",
            },
            "narwhal.scheduling.control loads narwhal.serving.router, through narwhal.helpers",
        ),
        (
            {"backends/vllm/inspections.py": "def run():\n    import yaml\n"},
            "narwhal/backends/vllm/inspections.py imports yaml",
        ),
        (
            {"backends/vllm/probe_reader.py": "from .. import shared\n"},
            "probe_reader.py imports ..",
        ),
        (
            {
                "profiling/probe/engine.py": "X = 1\n",
                "serving/b.py": "from narwhal.profiling.probe.engine import Missing\n",
            },
            "imports Missing from narwhal.profiling.probe.engine",
        ),
    ],
    ids=[
        "engine-string",
        "engine-name",
        "backend-import",
        "forbidden-import",
        "relative-import",
        "call-time-forbidden-import",
        "transitive-load",
        "standalone-third-party",
        "standalone-relative",
        "undefined-name",
    ],
)
def test_violations_names_each_broken_boundary(package, modules, expected):
    found = violations(package(modules))

    assert any(expected in line for line in found), found


def test_violations_reports_a_missing_standalone_module(package):
    source = package({})
    (source / STANDALONE[0]).unlink()

    assert violations(source) == [f"narwhal/{STANDALONE[0]}: standalone module is missing"]


def test_main_prints_each_violation_and_fails(package, capsys):
    status = main(package({"serving/a.py": "ENGINE = 'mooncake'\n"}))

    assert status == 1
    assert "serving/a.py" in capsys.readouterr().err


def test_main_passes_a_package_inside_its_boundaries(package):
    assert main(package({})) == 0
