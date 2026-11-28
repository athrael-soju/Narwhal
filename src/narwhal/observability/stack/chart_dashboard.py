"""Write the dashboard the Helm chart's Grafana serves, rendered as `make observe` renders it.

`python -m narwhal.observability.stack.chart_dashboard <out.json>` writes the file that
`helm install --set-file monitoring.grafana.dashboard=<out.json>` hands the chart.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from narwhal.observability.stack.artifacts import BASE, narwhal_dashboard

SOURCE = BASE / "grafana-narwhal.json"


def chart_dashboard(source: Path = SOURCE) -> str:
    """The rendered dashboard scoped to a fleet."""
    shipped = json.loads(source.read_text(encoding="utf-8"))
    return json.dumps(narwhal_dashboard(shipped), indent=2) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path, help="file to write the rendered dashboard to")
    args = parser.parse_args()
    try:
        args.out.write_text(chart_dashboard(), encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(f"wrote the dashboard to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
