"""Find the external tools that some tests run, and fail without one that a check requires."""

from __future__ import annotations

import functools
import os
import shutil
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

ROOT = Path(__file__).resolve().parents[1]
# A comma-separated list of tools whose tests fail, rather than skip, when the tool is missing.
REQUIRE = "NARWHAL_REQUIRE_TOOLS"
NO_HELM = "helm is not installed: run make chart-tools"

Test = TypeVar("Test", bound=Callable[..., Any])


def required(tool: str) -> bool:
    """Return whether `NARWHAL_REQUIRE_TOOLS` names `tool`."""
    return tool in {name.strip() for name in os.environ.get(REQUIRE, "").split(",")}


def _helm() -> str | None:
    """Return `$HELM`, then the pinned helm that `make chart-tools` installs, then one on PATH."""
    for found in (os.environ.get("HELM"), str(ROOT / "local" / "bin" / "helm")):
        if found and os.access(found, os.X_OK):
            return found
    return shutil.which("helm")


HELM = _helm()


def needs_helm(test: Test) -> Test:
    """Skip the test or class without helm, or fail it when `NARWHAL_REQUIRE_TOOLS` names helm."""
    if HELM is not None:
        return test
    if not required("helm"):
        return unittest.skip(NO_HELM)(test)
    if isinstance(test, type):

        def refuse(cls: type) -> None:
            raise AssertionError(NO_HELM)

        test.setUpClass = classmethod(refuse)  # type: ignore[attr-defined]
        return test

    @functools.wraps(test)
    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError(NO_HELM)

    return fail  # type: ignore[return-value]
