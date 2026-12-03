"""Test the installed-wheel smoke check."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.maintenance import check_installed

ROOT = Path(__file__).parents[2]


def test_main_refuses_a_package_imported_from_the_source_tree():
    with pytest.raises(AssertionError, match="src"):
        check_installed.main(["--expected-version", "0.0.0", "--source-root", str(ROOT)])
