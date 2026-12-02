"""Adaptive scheduling for disaggregated LLM inference."""

from importlib.metadata import PackageNotFoundError

from .provenance import installed_version

try:
    __version__ = installed_version()
except PackageNotFoundError:  # running from a source tree with no install
    __version__ = "0.0.0+unknown"

__all__ = ["__version__"]
