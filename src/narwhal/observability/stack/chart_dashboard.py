"""The dashboard the Helm chart's Grafana serves, rendered as `make observe` renders it.

`tools/maintenance/crd_schema.py` writes it into the chart, so `helm package` embeds it.
"""

from __future__ import annotations

import json
from pathlib import Path

from narwhal.observability.stack.artifacts import BASE, narwhal_dashboard

SOURCE = BASE / "grafana-narwhal.json"


def chart_dashboard(source: Path = SOURCE) -> str:
    """The rendered dashboard scoped to a fleet."""
    shipped = json.loads(source.read_text(encoding="utf-8"))
    return json.dumps(narwhal_dashboard(shipped), indent=2) + "\n"
