"""Tests for the shipped Prometheus alert rules, run with promtool."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from narwhal.observability import stack

RULES = Path(stack.__file__).with_name("prometheus-alerts.yml")
ROUTER = {"job": "narwhal-router", "fleet": "fleet", "instance": "router:8000"}


def series(name: str, value: int, **labels: str) -> dict[str, str]:
    """Input series of one router metric that holds a value for ten minutes."""
    selector = ",".join(f'{key}="{text}"' for key, text in (ROUTER | labels).items())
    return {"series": f"{name}{{{selector}}}", "values": f"{value}x40"}


def check(folder: Path, promtool, alert: str, inputs: list[dict], expected: list[dict]) -> None:
    """Assert that promtool finds the expected alerts after five minutes."""
    shutil.copy(RULES, folder / RULES.name)
    case: dict[str, Any] = {
        "interval": "15s",
        "input_series": inputs,
        "alert_rule_test": [{"eval_time": "5m", "alertname": alert, "exp_alerts": expected}],
    }
    test = {"rule_files": [RULES.name], "evaluation_interval": "15s", "tests": [case]}
    (folder / "test.yml").write_text(yaml.safe_dump(test))

    checked = promtool("test", "rules", "test.yml", folder=folder)

    assert checked.returncode == 0, checked.stdout.decode() + checked.stderr.decode()


def annotations(alert: str) -> dict[str, str]:
    """Annotations of a shipped rule."""
    rules = yaml.safe_load(RULES.read_text())["groups"][0]["rules"]
    return next(rule["annotations"] for rule in rules if rule.get("alert") == alert)


@pytest.mark.slow
@pytest.mark.parametrize(
    ("prefill", "decode", "starved"), [(0, 1, False), (1, 1, False), (0, 2, True)]
)
def test_pool_starved(tmp_path, promtool, prefill, decode, starved):
    inputs = [
        series("narwhal_router_lease_epoch", 1),
        series("narwhal_pool_instances", prefill, role="prefill"),
        series("narwhal_pool_instances", decode, role="decode"),
    ]
    text = annotations("NarwhalPoolStarved") | {"summary": "The prefill pool has no engine"}
    labels = ROUTER | {"role": "prefill", "severity": "warn"}
    expected = [{"exp_labels": labels, "exp_annotations": text}] if starved else []

    check(tmp_path, promtool, "NarwhalPoolStarved", inputs, expected)
