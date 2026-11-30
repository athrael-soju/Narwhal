"""The tree the suite runs from: a repository checkout, or a source distribution.

The source distribution leaves out the files only the repository uses: the image build
files and the dev container. A test that reads one skips in a source distribution, and still
fails in a checkout that lost the file.
"""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# A source distribution holds PKG-INFO at its root; the repository tracks none.
SDIST = (ROOT / "PKG-INFO").is_file()


def checkout_file(name: str) -> Path:
    """`name` under the root; in a source distribution without it, the calling test skips."""
    path = ROOT / name
    if SDIST and not path.exists():
        raise unittest.SkipTest(f"{name} is in the repository, not the source distribution")
    return path
