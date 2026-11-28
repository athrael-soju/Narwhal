"""The dashboard the Helm chart's Grafana serves is the one `make observe` renders."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from narwhal.observability.stack import chart_dashboard
from narwhal.observability.stack.artifacts import (
    BASE,
    narwhal_dashboard,
    render_dashboard,
    scope_to_fleet,
)


class ChartDashboardTests(unittest.TestCase):
    def setUp(self):
        self.source = json.loads((BASE / "grafana-narwhal.json").read_text())

    def test_the_dashboard_is_rendered_from_the_shipped_source(self):
        rendered = json.loads(chart_dashboard.chart_dashboard())
        self.assertEqual(rendered, scope_to_fleet(render_dashboard(self.source)))
        self.assertEqual(rendered, narwhal_dashboard(self.source))

    def test_the_command_writes_the_dashboard(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "dashboard.json"
            argv = ["chart_dashboard", str(out)]
            with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()):
                self.assertEqual(chart_dashboard.main(), 0)
            self.assertEqual(out.read_text(), chart_dashboard.chart_dashboard())


if __name__ == "__main__":
    unittest.main()
