"""Tests for the values, the scrape configuration and the disruption budgets of the Helm chart."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from narwhal.deployment.kubernetes.objects import ROUTER, labels
from tools.maintenance import chart_check

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy/helm/narwhal"
TOKEN_FILE = {"credentials_file": "/etc/prometheus/router-token"}


def helm() -> str:
    """Path of helm, from `make chart-tools` or the PATH."""
    local = ROOT / "local/bin/helm"
    found = str(local) if local.is_file() else shutil.which("helm")
    if found is None:
        if "helm" in os.environ.get("NARWHAL_REQUIRE_TOOLS", "").split(","):
            pytest.fail("helm is not present; run make chart-tools")
        pytest.skip("helm is not present")
    return found


def render(values: dict, tmp_path: Path) -> dict[tuple[str, str], dict]:
    """Objects that the chart renders for the values, by kind and name."""
    path = tmp_path / "values.json"
    path.write_text(json.dumps(values))
    rendered = subprocess.run(
        [helm(), "template", "narwhal", str(CHART), "--namespace", "example", "-f", str(path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    found = [item for item in yaml.safe_load_all(rendered) if item]
    return {(item["kind"], item["metadata"]["name"]): item for item in found}


@pytest.mark.slow
@pytest.mark.parametrize(
    ("secret", "expected"),
    [
        (None, {"name": "narwhal-router-token", "key": "token"}),
        ({"name": "routers", "key": "bearer"}, {"name": "routers", "key": "bearer"}),
    ],
    ids=["generated", "named"],
)
def test_the_chart_prometheus_sends_the_token_from_the_fleet_secret(tmp_path, secret, expected):
    values = chart_check.values()
    if secret is not None:
        values["monitoring"]["controlTokenSecret"] = secret

    objects = render(values, tmp_path)

    config = yaml.safe_load(objects["ConfigMap", "prometheus"]["data"]["prometheus.yml"])
    jobs = {job["job_name"]: job for job in config["scrape_configs"]}
    assert jobs["narwhal-router"]["authorization"] == TOKEN_FILE
    assert jobs["engines"]["http_sd_configs"][0]["authorization"] == TOKEN_FILE
    volume = objects["Deployment", "prometheus"]["spec"]["template"]["spec"]["volumes"][0]
    [source] = [item["secret"] for item in volume["projected"]["sources"] if "secret" in item]
    assert source == {
        "name": expected["name"],
        "optional": True,
        "items": [{"key": expected["key"], "path": "router-token"}],
    }


@pytest.mark.slow
def test_the_cluster_monitors_send_the_token_only_to_the_routers(tmp_path):
    objects = render(chart_check.cluster_monitoring(), tmp_path)

    bearer = {"type": "Bearer", "credentials": {"name": "narwhal-router-token", "key": "token"}}
    [endpoint] = objects["ServiceMonitor", "narwhal-routers"]["spec"]["endpoints"]
    [discovery] = objects["ScrapeConfig", "narwhal-engines"]["spec"]["httpSDConfigs"]
    [sidecars] = objects["PodMonitor", "narwhal-sidecars"]["spec"]["podMetricsEndpoints"]
    assert endpoint["authorization"] == bearer
    assert discovery["authorization"] == bearer
    assert "authorization" not in sidecars
    assert "authorization" not in objects["ScrapeConfig", "narwhal-engines"]["spec"]


@pytest.mark.slow
def test_the_router_budget_selects_the_router_pods_only(tmp_path):
    rendered = render(chart_check.values(), tmp_path)

    budget = rendered["PodDisruptionBudget", "narwhal-routers"]["spec"]
    assert budget["maxUnavailable"] == 1
    assert budget["selector"] == {"matchLabels": labels(ROUTER)}


@pytest.mark.slow
def test_the_router_budget_renders_with_the_values_of_an_earlier_release(tmp_path):
    rendered = render({**chart_check.values(), "routers": None}, tmp_path)

    assert ("PodDisruptionBudget", "narwhal-routers") in rendered


@pytest.mark.slow
def test_the_chart_accepts_the_units_of_kubernetes(tmp_path):
    values = chart_check.values()
    values["state"] = {**values.get("state", {}), "size": "4000000k"}

    render(values, tmp_path)

    values["state"]["size"] = "4000000K"
    with pytest.raises(subprocess.CalledProcessError) as refused:
        render(values, tmp_path)
    assert "/state/size" in refused.value.stderr
