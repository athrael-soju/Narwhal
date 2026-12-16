"""Tests for Helm chart monitoring and disruption budgets."""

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


ENGINE_GPU_RULES = [
    {"source_labels": ["namespace", "pod"], "regex": "example;engine-([0-9]+)", "action": "keep"},
    {
        "source_labels": ["pod"],
        "regex": "engine-([0-9]+)",
        "target_label": "iid",
        "replacement": "n${1}",
    },
]


def gpu_job(objects: dict) -> dict:
    """GPU scrape job of the chart's Prometheus configuration."""
    config = yaml.safe_load(objects["ConfigMap", "prometheus"]["data"]["prometheus.yml"])
    return next(job for job in config["scrape_configs"] if job["job_name"] == "gpus-kubernetes")


@pytest.mark.slow
def test_the_chart_prometheus_keeps_engine_pod_gpu_series(tmp_path):
    objects = render(chart_check.gpu_metrics(), tmp_path)

    assert gpu_job(objects)["metric_relabel_configs"] == ENGINE_GPU_RULES


@pytest.mark.slow
def test_the_chart_gpu_job_selects_gpu_operator_exporter_pods_by_default(tmp_path):
    [discovery] = gpu_job(render(chart_check.gpu_metrics(), tmp_path))["kubernetes_sd_configs"]

    assert discovery["namespaces"] == {"names": ["gpu-operator"]}
    assert discovery["selectors"] == [{"role": "pod", "label": "app=nvidia-dcgm-exporter"}]


@pytest.mark.slow
def test_the_chart_prometheus_gpu_configuration_passes_promtool(tmp_path, promtool):
    objects = render(chart_check.gpu_metrics(), tmp_path)
    config = objects["ConfigMap", "prometheus"]["data"]["prometheus.yml"]
    (tmp_path / "prometheus.yml").write_text(config)

    checked = promtool("check", "config", "--syntax-only", "prometheus.yml", folder=tmp_path)

    assert checked.returncode == 0, checked.stdout + checked.stderr


@pytest.mark.slow
def test_the_chart_prometheus_role_reads_only_exporter_pods(tmp_path):
    role = render(chart_check.gpu_metrics(), tmp_path)["Role", "example-narwhal-prometheus"]

    assert role["metadata"]["namespace"] == "gpu-operator"
    assert role["rules"] == [
        {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list", "watch"]}
    ]


@pytest.mark.slow
def test_the_chart_prometheus_role_binding_names_its_service_account(tmp_path):
    objects = render(chart_check.gpu_metrics(), tmp_path)

    assert objects["RoleBinding", "example-narwhal-prometheus"]["subjects"] == [
        {"kind": "ServiceAccount", "name": "prometheus", "namespace": "example"}
    ]


@pytest.mark.slow
def test_the_chart_prometheus_mounts_its_token_with_gpu_metrics(tmp_path):
    objects = render(chart_check.gpu_metrics(), tmp_path)

    spec = objects["Deployment", "prometheus"]["spec"]["template"]["spec"]
    assert (spec["serviceAccountName"], spec["automountServiceAccountToken"]) == (
        "prometheus",
        True,
    )


@pytest.mark.slow
def test_the_chart_prometheus_mounts_no_token_without_gpu_metrics(tmp_path):
    objects = render(chart_check.values(), tmp_path)

    spec = objects["Deployment", "prometheus"]["spec"]["template"]["spec"]
    assert spec["automountServiceAccountToken"] is False
    assert ("ServiceAccount", "prometheus") not in objects
    assert ("Role", "example-narwhal-prometheus") not in objects


@pytest.mark.slow
def test_the_cluster_gpu_monitor_selects_gpu_operator_exporter_pods_by_default(tmp_path):
    spec = render(chart_check.cluster_gpu_metrics(), tmp_path)["PodMonitor", "narwhal-gpus"]["spec"]

    assert spec["namespaceSelector"] == {"matchNames": ["gpu-operator"]}
    assert spec["selector"] == {"matchLabels": {"app": "nvidia-dcgm-exporter"}}


@pytest.mark.slow
def test_the_cluster_gpu_monitor_keeps_engine_pod_gpu_series(tmp_path):
    objects = render(chart_check.cluster_gpu_metrics(), tmp_path)

    [endpoint] = objects["PodMonitor", "narwhal-gpus"]["spec"]["podMetricsEndpoints"]
    assert endpoint["metricRelabelings"][-2:] == [
        {
            "action": "keep",
            "sourceLabels": ["namespace", "pod"],
            "regex": "example;engine-([0-9]+)",
        },
        {
            "sourceLabels": ["pod"],
            "regex": "engine-([0-9]+)",
            "targetLabel": "iid",
            "replacement": "n${1}",
        },
    ]


@pytest.mark.slow
def test_the_cluster_gpu_monitor_reads_the_exporter_namespace_label(tmp_path):
    objects = render(chart_check.cluster_gpu_metrics(), tmp_path)

    [endpoint] = objects["PodMonitor", "narwhal-gpus"]["spec"]["podMetricsEndpoints"]
    assert endpoint["metricRelabelings"][0] == {
        "sourceLabels": ["exported_namespace"],
        "regex": "(.+)",
        "targetLabel": "namespace",
    }


@pytest.mark.slow
def test_the_chart_prometheus_mounts_every_target_file_it_reads(tmp_path):
    objects = render(chart_check.values(), tmp_path)

    config = yaml.safe_load(objects["ConfigMap", "prometheus"]["data"]["prometheus.yml"])
    read = {
        path
        for job in config["scrape_configs"]
        for discovery in job.get("file_sd_configs", [])
        for path in discovery["files"]
    }
    volume = objects["Deployment", "prometheus"]["spec"]["template"]["spec"]["volumes"][0]
    mounted = {
        f"/etc/prometheus/{item['path']}"
        for source in volume["projected"]["sources"]
        for item in next(iter(source.values()))["items"]
    }
    assert read <= mounted


@pytest.mark.slow
def test_the_chart_gpu_job_names_its_series_gpus(tmp_path):
    objects = render(chart_check.gpu_metrics(), tmp_path)

    config = yaml.safe_load(objects["ConfigMap", "prometheus"]["data"]["prometheus.yml"])
    jobs = {job["job_name"]: job for job in config["scrape_configs"]}
    assert jobs["gpus-kubernetes"]["relabel_configs"] == [
        {
            "source_labels": ["__meta_kubernetes_pod_container_port_name"],
            "regex": "metrics",
            "action": "keep",
        },
        {"target_label": "job", "replacement": "gpus"},
        {"target_label": "fleet", "replacement": "narwhal"},
    ]


@pytest.mark.slow
def test_the_chart_gpu_job_reads_the_configured_exporter(tmp_path):
    values = chart_check.gpu_metrics()
    values["monitoring"]["gpuMetrics"] |= {
        "namespace": "dcgm",
        "podLabels": {"app": "dcgm-exporter", "release": "dcgm"},
        "port": "dcgm",
    }

    job = gpu_job(render(values, tmp_path))

    [discovery] = job["kubernetes_sd_configs"]
    assert discovery["namespaces"] == {"names": ["dcgm"]}
    assert discovery["selectors"] == [{"role": "pod", "label": "app=dcgm-exporter,release=dcgm"}]
    assert job["relabel_configs"][0]["regex"] == "dcgm"


@pytest.mark.slow
def test_the_chart_gpu_job_labels_its_series_with_the_configured_fleet(tmp_path):
    values = chart_check.gpu_metrics()
    values["monitoring"]["fleet"] = "prod"

    job = gpu_job(render(values, tmp_path))

    assert job["relabel_configs"][-1] == {"target_label": "fleet", "replacement": "prod"}


@pytest.mark.slow
def test_the_chart_prometheus_binds_the_role_in_the_exporter_namespace(tmp_path):
    objects = render(chart_check.gpu_metrics(), tmp_path)

    binding = objects["RoleBinding", "example-narwhal-prometheus"]
    assert binding["metadata"]["namespace"] == "gpu-operator"
    assert binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "Role",
        "name": "example-narwhal-prometheus",
    }


@pytest.mark.slow
def test_the_chart_prometheus_configuration_holds_every_target_file_it_mounts(tmp_path):
    objects = render(chart_check.values(), tmp_path)

    volume = objects["Deployment", "prometheus"]["spec"]["template"]["spec"]["volumes"][0]
    [source] = [
        item["configMap"]
        for item in volume["projected"]["sources"]
        if item.get("configMap", {}).get("name") == "prometheus"
    ]
    assert {item["key"] for item in source["items"]} <= set(
        objects["ConfigMap", "prometheus"]["data"]
    )


@pytest.mark.slow
def test_the_cluster_gpu_monitor_names_its_series_gpus(tmp_path):
    objects = render(chart_check.cluster_gpu_metrics(), tmp_path)

    [endpoint] = objects["PodMonitor", "narwhal-gpus"]["spec"]["podMetricsEndpoints"]
    assert endpoint["relabelings"] == [
        {"targetLabel": "job", "replacement": "gpus"},
        {"action": "labeldrop", "regex": "container|endpoint|namespace|pod"},
        {"replacement": "narwhal", "targetLabel": "fleet"},
    ]


@pytest.mark.slow
def test_the_cluster_gpu_monitor_reads_the_configured_port(tmp_path):
    values = chart_check.cluster_gpu_metrics()
    values["monitoring"]["gpuMetrics"]["port"] = "dcgm"

    objects = render(values, tmp_path)

    [endpoint] = objects["PodMonitor", "narwhal-gpus"]["spec"]["podMetricsEndpoints"]
    assert endpoint["port"] == "dcgm"


EXPORTER_LABELS = {"app.kubernetes.io/name": "dcgm-exporter"}


@pytest.mark.slow
def test_the_chart_gpu_job_replaces_the_default_exporter_labels(tmp_path):
    values = chart_check.gpu_metrics()
    values["monitoring"]["gpuMetrics"]["podLabels"] = EXPORTER_LABELS

    objects = render(values, tmp_path)

    config = yaml.safe_load(objects["ConfigMap", "prometheus"]["data"]["prometheus.yml"])
    job = next(job for job in config["scrape_configs"] if job["job_name"] == "gpus-kubernetes")
    [discovery] = job["kubernetes_sd_configs"]
    assert discovery["selectors"] == [
        {"role": "pod", "label": "app.kubernetes.io/name=dcgm-exporter"}
    ]


@pytest.mark.slow
def test_the_cluster_gpu_monitor_replaces_the_default_exporter_labels(tmp_path):
    values = chart_check.cluster_gpu_metrics()
    values["monitoring"]["gpuMetrics"]["podLabels"] = EXPORTER_LABELS

    objects = render(values, tmp_path)

    assert objects["PodMonitor", "narwhal-gpus"]["spec"]["selector"] == {
        "matchLabels": EXPORTER_LABELS
    }


@pytest.mark.slow
def test_the_cluster_monitors_leave_out_the_gpu_monitor_by_default(tmp_path):
    assert ("PodMonitor", "narwhal-gpus") not in render(chart_check.cluster_monitoring(), tmp_path)


@pytest.mark.slow
def test_the_cluster_gpu_monitor_scrapes_at_the_stack_interval(tmp_path):
    objects = render(chart_check.cluster_gpu_metrics(), tmp_path)

    [endpoint] = objects["PodMonitor", "narwhal-gpus"]["spec"]["podMetricsEndpoints"]
    assert endpoint["interval"] == "5s"


@pytest.mark.slow
def test_the_cluster_monitors_need_the_gpu_job_of_the_stack(tmp_path):
    chart = tmp_path / "chart"
    shutil.copytree(CHART, chart)
    config = chart / "files/observability/prometheus.yml"
    document = yaml.safe_load(config.read_text())
    document["scrape_configs"] = [
        job for job in document["scrape_configs"] if job["job_name"] != "gpus"
    ]
    config.write_text(yaml.safe_dump(document))
    values = tmp_path / "values.json"
    values.write_text(json.dumps(chart_check.cluster_monitoring()))

    rendered = subprocess.run(
        [helm(), "template", "narwhal", str(chart), "--namespace", "example", "-f", str(values)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert "prometheus.yml lacks the job gpus" in rendered.stderr


@pytest.mark.slow
@pytest.mark.parametrize(
    "setting",
    [{"podLabels": {"app/name/x": "dcgm"}}, {"interval": "5s"}],
    ids=["label-name", "unknown"],
)
def test_the_chart_refuses_an_unusable_gpu_setting(tmp_path, setting):
    values = chart_check.gpu_metrics()
    values["monitoring"]["gpuMetrics"] |= setting

    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        render(values, tmp_path)

    assert "don't meet the specifications of the schema" in excinfo.value.stderr
