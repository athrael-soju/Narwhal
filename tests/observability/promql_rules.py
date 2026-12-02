"""The shipped Prometheus rules and the series the PromQL tests feed them."""

import json

from narwhal.observability.stack import artifacts

SHIPPED = json.loads((artifacts.BASE / "grafana-narwhal.json").read_text())


def series(name: str, labels: str, values: str) -> list[str]:
    return [f"      - series: {json.dumps(f'{name}{{{labels}}}')}", f"        values: {values!r}"]


def samples_test(expr: str, at: int, expected: dict[str, float]) -> list[str]:
    """Expect `expr` at `at` seconds to return exactly the `expected` labelled samples."""
    lines = [
        f"      - expr: {json.dumps(expr)}",
        f"        eval_time: {at}s",
        "        exp_samples:" + ("" if expected else " []"),
    ]
    for labels, value in sorted(expected.items()):
        lines += [f"          - labels: {json.dumps(labels)}", f"            value: {value}"]
    return lines
