"""Dashboard JSON shipped in the Helm chart."""

from __future__ import annotations

import json
from pathlib import Path

from narwhal.observability.stack.artifacts import BASE, narwhal_dashboard

SOURCE = BASE / "grafana-narwhal.json"


def chart_dashboard(source: Path = SOURCE) -> str:
    """JSON text of the rendered dashboard for the chart."""
    shipped = json.loads(source.read_text(encoding="utf-8"))
    return json.dumps(narwhal_dashboard(shipped), indent=2) + "\n"
