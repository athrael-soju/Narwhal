"""Tests for the dashboard rendering and the staged Prometheus and Grafana files."""

from __future__ import annotations

import json
import re

import pytest
import yaml

from narwhal.backends import load as load_backend
from narwhal.backends import names as backend_names
from narwhal.observability.stack.artifacts import (
    BASE,
    FLEET_MATCHER,
    narwhal_dashboard,
    render_dashboard,
    render_prometheus,
    scope_to_fleet,
    stage_artifacts,
    tool_target,
)
from narwhal.observability.stack.chart_dashboard import chart_dashboard
from narwhal.observability.stack.make_targets import load_contract
from narwhal.observability.tools import METRICS_URL_ENV

SHIPPED = json.loads((BASE / "grafana-narwhal.json").read_text())
PROMETHEUS_YML = (BASE / "prometheus.yml").read_text()
TOKEN = "ab" * 32
SERIES = [load_backend(name).metrics.dashboard_series for name in backend_names()]


def source(**elements: object) -> dict:
    """Dashboard source with one element and one layout item for each expression."""
    items = [{"spec": {"element": {"name": name}}} for name in elements]
    rows = [{"spec": {"layout": {"spec": {"items": items}}}}]
    return {
        "spec": {
            "elements": {name: {"expr": expr} for name, expr in elements.items()},
            "layout": {"spec": {"rows": rows}},
            "variables": [{"spec": {"name": "DS_PROMETHEUS"}}, {"spec": {"name": "router"}}],
        }
    }


def test_a_series_placeholder_becomes_the_query_of_every_backend_that_defines_it():
    rendered = render_dashboard(source(p='sum(<<running{job="engines"}>>)'))

    expr = rendered["spec"]["elements"]["p"]["expr"]
    queries = [m["running"].replace("@sel", 'job="engines"') for m in SERIES if "running" in m]
    assert queries
    assert all(f"({query})" in expr for query in queries)
    assert "<<" not in expr


def test_an_element_whose_series_no_backend_defines_leaves_the_dashboard():
    rendered = render_dashboard(source(kept="up", gone='<<no_such_series{job="engines"}>>'))

    assert list(rendered["spec"]["elements"]) == ["kept"]
    [row] = rendered["spec"]["layout"]["spec"]["rows"]
    assert [i["spec"]["element"]["name"] for i in row["spec"]["layout"]["spec"]["items"]] == [
        "kept"
    ]


def test_render_dashboard_rejects_a_placeholder_it_cannot_fill():
    document = source(p="up")
    document["spec"]["title"] = "<<release>>"

    with pytest.raises(ValueError, match="release"):
        render_dashboard(document)


def test_scope_to_fleet_adds_the_fleet_matcher_and_variable():
    document = source(
        bare="rate(narwhal_served_total{}[5m])",
        labeled='narwhal_router_ready{instance=~"$router"}',
        legend="up",
    )
    document["spec"]["elements"]["legend"]["legendFormat"] = "{{instance}} ${router}"

    scoped = scope_to_fleet(document)

    elements = scoped["spec"]["elements"]
    assert elements["bare"]["expr"] == f"rate(narwhal_served_total{{{FLEET_MATCHER}}}[5m])"
    assert elements["labeled"]["expr"] == (
        f'narwhal_router_ready{{{FLEET_MATCHER},instance=~"$router"}}'
    )
    assert elements["legend"]["legendFormat"] == "{{instance}} ${router}"
    names = [variable["spec"]["name"] for variable in scoped["spec"]["variables"]]
    assert names == ["DS_PROMETHEUS", "fleet", "router"]


def test_the_shipped_dashboard_renders_with_every_placeholder_filled():
    text = json.dumps(narwhal_dashboard(SHIPPED))

    assert "<<" not in text
    assert FLEET_MATCHER.replace('"', '\\"') in text


def _queries(value: object) -> list[str]:
    """Every PromQL expression in a dashboard document."""
    if isinstance(value, dict):
        own = [value["expr"]] if isinstance(value.get("expr"), str) else []
        return own + [query for item in value.values() for query in _queries(item)]
    if isinstance(value, list):
        return [query for item in value for query in _queries(item)]
    return []


@pytest.mark.parametrize(
    ("current", "earlier"),
    [
        ("DCGM_FI_DEV_GPU_UTIL_RATIO", r"DCGM_FI_DEV_GPU_UTIL\{[^}]*\} / 100\)"),
        ("DCGM_FI_DEV_BOARD_POWER_WATTS", r"DCGM_FI_DEV_POWER_USAGE\{[^}]*\}\)"),
        ("DCGM_FI_DEV_FB_USED_BYTES", r"DCGM_FI_DEV_FB_USED\{[^}]*\} \* 1048576\)"),
    ],
)
def test_the_dashboard_reads_each_gpu_series_under_both_exporter_names(current, earlier):
    reading = [query for query in _queries(SHIPPED) if f"{current}{{" in query]

    assert reading
    assert all(re.search(earlier, query) for query in reading)


def test_the_dashboard_reads_gpu_series_from_the_gpus_job():
    selectors = [
        labels
        for query in _queries(SHIPPED)
        for labels in re.findall(r"DCGM_FI_\w+\{([^}]*)\}", query)
    ]

    assert selectors
    assert all('job="gpus"' in labels for labels in selectors)


@pytest.fixture(scope="module")
def mounts(tmp_path_factory):
    """Mount directory staged for a single router and one tool target."""
    root = tmp_path_factory.mktemp("stage") / "mounts"
    stage_artifacts(load_contract(["http://10.0.0.1:8000"]), "127.0.0.1:18030", TOKEN, root=root)
    return root


@pytest.fixture(scope="module")
def chart():
    """Dashboard JSON of the chart."""
    return chart_dashboard()


def test_the_chart_dashboard_matches_the_dashboard_the_stack_stages(mounts, chart):
    assert chart == (mounts / "grafana-dashboards" / "narwhal.json").read_text()


def test_a_stack_without_sidecars_or_alertmanager_stages_empty_target_lists(mounts):
    assert json.loads((mounts / "prometheus/targets/sidecars.json").read_text()) == []
    assert "targets: []" in (mounts / "prometheus/prometheus.yml").read_text()


def test_render_prometheus_fills_the_origins_fleet_and_alertmanager():
    contract = load_contract(
        ["http://10.0.0.1:8000"], fleet="prod", alertmanager="https://am:9443/am"
    )

    text = render_prometheus(PROMETHEUS_YML, contract)

    assert "<<" not in text
    assert "http://10.0.0.1:8000/narwhal/targets" in text
    assert 'replacement: "prod"' in text
    assert "scheme: https" in text
    assert 'path_prefix: "/am"' in text
    assert 'targets: ["am:9443"]' in text


def test_render_prometheus_rejects_a_configuration_without_a_placeholder(single_router):
    text = PROMETHEUS_YML.replace("<<fleet>>", '"x"')

    with pytest.raises(ValueError, match="<<fleet>>"):
        render_prometheus(text, single_router)


def test_tool_target_rejects_an_origin_that_names_the_variable():
    with pytest.raises(ValueError, match=METRICS_URL_ENV):
        tool_target({METRICS_URL_ENV: "http://h:18030/metrics"})


def test_stage_artifacts_writes_every_mount_with_container_permissions(mounts):
    files = sorted(str(p.relative_to(mounts)) for p in mounts.rglob("*") if p.is_file())
    assert files == [
        "grafana-dashboards/narwhal.json",
        "grafana-provisioning/dashboards/narwhal.yml",
        "grafana-provisioning/datasources/prometheus.yml",
        "prometheus/prometheus-alerts.yml",
        "prometheus/prometheus.yml",
        "prometheus/router-token",
        "prometheus/targets/gpus.json",
        "prometheus/targets/router.json",
        "prometheus/targets/sidecars.json",
        "prometheus/targets/tools.json",
        "prometheus/targets/witness.json",
    ]
    assert mounts.stat().st_mode & 0o777 == 0o700
    assert {p.stat().st_mode & 0o777 for p in mounts.rglob("*") if p.is_dir()} == {0o755}
    assert {(mounts / f).stat().st_mode & 0o777 for f in files} == {0o644}
    tools = json.loads((mounts / "prometheus/targets/tools.json").read_text())
    assert tools == [{"targets": ["127.0.0.1:18030"]}]
    assert "10.0.0.1:8000" in (mounts / "prometheus/prometheus.yml").read_text()


def test_prometheus_sends_the_staged_token_to_the_router_and_its_engine_targets(mounts):
    config = yaml.safe_load((mounts / "prometheus/prometheus.yml").read_text())
    jobs = {job["job_name"]: job for job in config["scrape_configs"]}
    token_file = {"credentials_file": "/etc/prometheus/router-token"}

    assert (mounts / "prometheus/router-token").read_text() == TOKEN
    assert jobs["narwhal-router"]["authorization"] == token_file
    assert jobs["engines"]["http_sd_configs"][0]["authorization"] == token_file
    assert all("authorization" not in jobs[name] for name in ("engines", "sidecars"))


def staged_jobs(mounts) -> dict:
    """Scrape jobs of the staged Prometheus configuration, by name."""
    config = yaml.safe_load((mounts / "prometheus/prometheus.yml").read_text())
    return {job["job_name"]: job for job in config["scrape_configs"]}


def test_prometheus_reads_the_gpu_targets_from_their_file(mounts):
    files = staged_jobs(mounts)["gpus"]["file_sd_configs"]

    assert files == [{"files": ["/etc/prometheus/targets/gpus.json"]}]


def test_prometheus_labels_the_gpu_series_with_the_fleet(mounts):
    jobs = staged_jobs(mounts)

    assert jobs["gpus"]["relabel_configs"] == jobs["narwhal-router"]["relabel_configs"]


def test_prometheus_keeps_only_the_series_of_each_engine_gpu(mounts):
    assert staged_jobs(mounts)["gpus"]["metric_relabel_configs"] == [
        {"source_labels": ["UUID"], "target_label": "engine_gpu", "action": "keepequal"},
        {"regex": "engine_gpu", "action": "labeldrop"},
    ]


@pytest.mark.slow
def test_staged_prometheus_configuration_passes_promtool(mounts, promtool):
    checked = promtool(
        "check", "config", "--syntax-only", "prometheus/prometheus.yml", folder=mounts
    )

    assert checked.returncode == 0, checked.stdout + checked.stderr


def test_stage_artifacts_rejects_a_symlinked_mount_directory(tmp_path, single_router):
    (tmp_path / "mounts").symlink_to(tmp_path)

    with pytest.raises(ValueError, match="real directory"):
        stage_artifacts(single_router, None, TOKEN, root=tmp_path / "mounts")


def _element_queries(name: str) -> list[str]:
    """PromQL expressions of one shipped dashboard element."""
    return _queries(SHIPPED["spec"]["elements"][name])


@pytest.mark.parametrize("panel", ["panel-115", "panel-117"], ids=["busy", "power"])
def test_the_engine_table_reads_each_gpu_column_as_its_panel_does(panel):
    [query] = _element_queries(panel)

    assert any(row.startswith(f"({query}) and on(iid)") for row in _element_queries("panel-7"))


GPU_SERIES = {
    "DCGM_FI_DEV_GPU_UTIL_RATIO": [("a", "n1", 0.5), ("c", "n2", 0.1)],
    "DCGM_FI_DEV_GPU_UTIL": [("a", "n1", 50), ("b", "n1", 100), ("c", "n2", 10)],
    "DCGM_FI_DEV_BOARD_POWER_WATTS": [("a", "n1", 300), ("c", "n2", 100)],
    "DCGM_FI_DEV_POWER_USAGE": [("a", "n1", 300), ("b", "n1", 500), ("c", "n2", 100)],
    "DCGM_FI_DEV_FB_USED_BYTES": [("a", "n1", 2 * 2**30), ("c", "n2", 2**29)],
    "DCGM_FI_DEV_FB_USED": [("a", "n1", 2048), ("b", "n1", 1024), ("c", "n2", 512)],
}


@pytest.mark.slow
@pytest.mark.parametrize(
    ("panel", "value"),
    [("panel-115", 0.75), ("panel-116", 3 * 2**30), ("panel-117", 800)],
    ids=["busy-mean", "memory-total", "power-total"],
)
def test_gpu_panels_count_each_gpu_once(tmp_path, promtool, panel, value):
    [query] = _element_queries(panel)
    series = [
        {"series": f'{name}{{job="gpus",UUID="GPU-{uuid}",iid="{iid}"}}', "values": f"{v}x4"}
        for name, rows in GPU_SERIES.items()
        for uuid, iid, v in rows
    ]
    case = {
        "interval": "15s",
        "input_series": series,
        "promql_expr_test": [
            {
                "expr": query.replace("$iid", "n1"),
                "eval_time": "30s",
                "exp_samples": [{"labels": '{iid="n1"}', "value": value}],
            }
        ],
    }
    (tmp_path / "test.yml").write_text(yaml.safe_dump({"rule_files": [], "tests": [case]}))

    checked = promtool("test", "rules", "test.yml", folder=tmp_path)

    assert checked.returncode == 0, checked.stdout.decode() + checked.stderr.decode()
