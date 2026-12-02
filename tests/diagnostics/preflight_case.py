"""Base case the preflight check tests share: a temporary fleet and captured stdout."""

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from tests.fixtures import fleet


class PreflightCase(unittest.IsolatedAsyncioTestCase):
    """Runs each test against a synthetic fleet in a temporary folder, with stdout captured."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = fleet(Path(folder.name))
        output = redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
