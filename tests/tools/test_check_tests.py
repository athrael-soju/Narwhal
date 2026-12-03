"""The suite checker accepts a suite that follows the rules and names each violation."""

from __future__ import annotations

import pytest

from tests.support.suites import function_source as function
from tests.support.suites import write_suite
from tools.maintenance import check_tests

HEADER = "import pytest\n\n\n"
VIOLATIONS = [
    pytest.param(
        {"pkg/test_long.py": HEADER + function() + "\n" * 400},
        "tests/pkg/test_long.py: 406 lines, over the limit of 400",
        id="module over the line limit",
    ),
    pytest.param(
        {"pkg/test_a.py": HEADER + function() + "# padding\n" * 60},
        "tests/pkg: 66 lines, over its budget of 60",
        id="package over its budget",
    ),
    pytest.param(
        {"pkg/test_a.py": HEADER + function(marker="")},
        "test_adds names no behaviour",
        id="no behaviour",
    ),
    pytest.param(
        {"pkg/test_a.py": HEADER + function(marker='"ABC-009"')},
        "test_adds names ABC-009, which no inventory holds",
        id="unknown behaviour",
    ),
    pytest.param(
        {"pkg/test_a.py": HEADER + function(marker='"ABC-002"')},
        "test_adds names ABC-002, which no inventory holds",
        id="retired behaviour",
    ),
    pytest.param(
        {"pkg/test_a.py": HEADER + "@pytest.fixture\ndef fleet():\n    return {}\n"},
        "fleet is a helper; shared helpers live in tests/support",
        id="fixture in a test module",
    ),
    pytest.param(
        {"pkg/test_a.py": HEADER + "def build():\n    return {}\n"},
        "build is a helper; shared helpers live in tests/support",
        id="helper function in a test module",
    ),
    pytest.param(
        {"pkg/conftest.py": HEADER + "@pytest.fixture\ndef fleet():\n    return {}\n"},
        "tests/pkg/conftest.py:5: fleet is a helper",
        id="fixture in a package conftest",
    ),
    pytest.param(
        {"pkg/test_a.py": HEADER + "class FakeEngine:\n    pass\n"},
        "class FakeEngine; tests are functions",
        id="class in a test module",
    ),
    pytest.param(
        {"pkg/test_a.py": "from narwhal.pkg.mod import _hidden\n"},
        "imports private name narwhal.pkg.mod._hidden",
        id="private name",
    ),
    pytest.param(
        {"pkg/test_a.py": "import tools.maintenance._internal\n"},
        "imports private name tools.maintenance._internal",
        id="private module",
    ),
    pytest.param(
        {"pkg/test_a.py": HEADER + function("test_one") + "\n\n" + function("test_two")},
        "test_two repeats the body of tests/pkg/test_a.py:5: test_one",
        id="repeated body",
    ),
    pytest.param(
        {"test_stray.py": HEADER + function()},
        "tests/test_stray.py: a test module belongs in tests/<package>",
        id="module outside a package",
    ),
]


@pytest.mark.behaviour("TLS-001")
def test_a_suite_that_follows_the_rules_passes(tmp_path, capsys):
    files = {
        "__init__.py": "",
        "conftest.py": HEADER + "@pytest.fixture\ndef fleet():\n    return {}\n",
        "support/builders.py": "class FakeEngine:\n    pass\n\n\ndef build():\n    return {}\n",
        "pkg/__init__.py": "",
        "pkg/test_a.py": HEADER
        + function("test_one")
        + "\n\n"
        + function("test_two", body="assert 2 > 1"),
    }
    root = write_suite(tmp_path, files)

    assert check_tests.main(["--root", str(root)]) == 0
    assert capsys.readouterr().err == ""


@pytest.mark.behaviour("TLS-002", "TLS-003", "TLS-004", "TLS-005", "TLS-006", "TLS-007", "TLS-008")
@pytest.mark.parametrize(("files", "problem"), VIOLATIONS)
def test_a_violation_fails_the_check_and_is_named(tmp_path, capsys, files, problem):
    root = write_suite(tmp_path, files)

    assert check_tests.main(["--root", str(root)]) == 1
    assert problem in capsys.readouterr().err
