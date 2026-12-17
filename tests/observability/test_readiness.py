"""Tests for the readiness checks of the stack services and their target collection."""

from __future__ import annotations

import io
import urllib.error
import urllib.parse
from functools import partial

import pytest
import yaml

from narwhal.observability.stack.make_targets import load_contract
from narwhal.observability.stack.start.readiness import (
    GPU_SERIES_QUERY,
    verify_dashboard_contract,
    wait_collection,
    wait_ready,
)
from narwhal.observability.stack.start.services import StartupError, configured_services

PROMETHEUS, GRAFANA = configured_services({})
P, G = PROMETHEUS.listener.url, GRAFANA.listener.url
TARGETS, QUERY = f"{P}/api/v1/targets", f"{P}/api/v1/query"
ENGINES = "http://10.0.0.1:8000/narwhal/targets"
TOKEN = "ab" * 32
PAIR = load_contract(["http://10.0.0.1:8000,http://10.0.0.2:8000"], "http://10.0.0.9:8080")


def target(pool: str, authority: str, health: str = "up", **labels: str) -> dict:
    """Active target row of Prometheus."""
    url = f"http://{authority}/metrics"
    return {"scrapePool": pool, "scrapeUrl": url, "health": health, "labels": labels}


def active(*rows: dict) -> tuple[int, dict]:
    """Targets answer of Prometheus with the given rows."""
    return 200, {"data": {"activeTargets": list(rows)}}


def ready(*values: tuple[str, str]) -> tuple[int, dict]:
    """Query answer of Prometheus with one narwhal_router_ready value for each instance."""
    result = [{"metric": {"instance": i}, "value": [0, v]} for i, v in values]
    return 200, {"data": {"result": result}}


def refusal(body: str) -> urllib.error.HTTPError:
    """HTTP 503 of the engine targets route with a body."""
    return urllib.error.HTTPError(ENGINES, 503, "Unavailable", {}, io.BytesIO(body.encode()))


ROUTER_UP = target("narwhal-router", "10.0.0.1:8000")
ENGINE_UP = target("engines", "10.0.1.1:8000", iid="e0")
STANDBY = '{"error": {"message": "standby", "reason": "lease_held"}}'


@pytest.fixture
def wait(stack, clock):
    """Runner of wait_ready on the fake stack and the fake clock."""

    def run(get, timeout_s=60.0):
        services = (PROMETHEUS, GRAFANA)
        return wait_ready(
            services, stack, get=get, timeout_s=timeout_s, clock=clock, sleep=clock.sleep
        )

    return run


@pytest.fixture
def collect(clock):
    """Runner of wait_collection with a 1 s timeout on the fake clock."""

    def run(contract, get):
        return wait_collection(
            PROMETHEUS, contract, TOKEN, get=get, timeout_s=1, clock=clock, sleep=clock.sleep
        )

    return run


def test_the_shipped_dashboard_contract_passes(dashboard_document):
    verify_dashboard_contract(dashboard_document())


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        pytest.param({"metadata": {"name": "x"}}, "UID narwhal-router", id="name"),
        pytest.param({"spec": {"variables": []}}, "the router variable", id="no-router-variable"),
        pytest.param({"router": {"includeAll": False}}, "default to every", id="not-all"),
        pytest.param({"router": {"allValue": "$^"}}, "default to every", id="all-value"),
        pytest.param({"router": {"current": {"value": "r"}}}, "default to every", id="current"),
        pytest.param({"expr": 'up{instance="$router"}'}, "regex instance", id="exact-match"),
        pytest.param({"expr": "up"}, "zero router-scoped", id="no-router-query"),
    ],
)
def test_verify_dashboard_contract_rejects_a_dashboard_that_hides_routers(
    dashboard_document, change, cause
):
    document = dashboard_document(
        change.get("router"), change.get("expr", 'up{instance=~"$router"}')
    )
    document |= {key: value for key, value in change.items() if key in ("metadata", "spec")}

    with pytest.raises(StartupError, match=cause):
        verify_dashboard_contract(document)


def test_wait_ready_returns_the_launched_containers_once_every_check_passes(
    wait, stack, fake_get, healthy_services, clock
):
    launched = wait(fake_get(healthy_services))

    assert set(launched) == {"prometheus", "grafana"}
    assert (stack.protected, clock.now) == (1, 0)


def test_wait_ready_polls_until_a_starting_container_runs(
    wait, stack, make_container, fake_get, healthy_services, clock
):
    starting = [make_container(), make_container(status="created"), make_container()]
    stack.containers["prometheus"] = starting

    wait(fake_get(healthy_services))

    assert (stack.protected, clock.now) == (1, 1)


@pytest.mark.parametrize(
    ("readings", "cause"),
    [
        pytest.param([None], "zero containers for prometheus", id="no-container"),
        pytest.param([{"image": "prom:latest"}], "uses 'prom:latest'", id="other-image"),
        pytest.param([{}, None], "disappeared", id="disappeared"),
        pytest.param([{}, {"cid": "f" * 64}], "from aaaaaaaaaaaa to ffffffffffff", id="replaced"),
        pytest.param([{}, {"status": "exited"}], "entered exited", id="exited"),
    ],
)
def test_wait_ready_fails_when_the_prometheus_container_is_not_the_one_launched(
    wait, stack, make_container, fake_get, healthy_services, readings, cause
):
    stack.containers["prometheus"] = [None if r is None else make_container(**r) for r in readings]

    with pytest.raises(StartupError, match=cause):
        wait(fake_get(healthy_services))


@pytest.mark.parametrize(
    ("url", "answer", "cause"),
    [
        pytest.param(f"{P}/-/ready", (503, ""), "HTTP 503", id="prometheus-not-ready"),
        pytest.param(f"{P}/api/v1/status/buildinfo", (200, {}), "None", id="prometheus-version"),
        pytest.param(f"{G}/api/health", (200, {}), "database ok", id="grafana-database"),
        pytest.param(
            f"{G}/api/datasources/name/Prometheus",
            (200, {"type": "prometheus", "url": "http://prom:9090"}),
            "'http://prom:9090'",
            id="datasource-url",
        ),
        pytest.param(f"{G}/apis/dashboard.grafana.app", (404, {}), "HTTP 404", id="no-dashboard"),
        pytest.param("http://127.0.0.1:8081/healthz", (200, "busy"), "renderer", id="renderer"),
    ],
)
def test_wait_ready_times_out_naming_the_failed_check(
    wait, fake_get, healthy_services, clock, url, answer, cause
):
    with pytest.raises(StartupError, match=rf"exceeded 3s: .*{cause}"):
        wait(fake_get(healthy_services | {url: answer}), timeout_s=3)
    assert clock.now == 3


def test_wait_collection_returns_no_warning_for_a_ready_single_router(
    collect, single_router, fake_get, collection
):
    get = fake_get(collection)

    assert collect(single_router, get) == []
    assert get.headers[ENGINES] == {"Authorization": f"Bearer {TOKEN}"}


def test_wait_collection_warns_about_a_down_router_of_a_pair_while_the_other_serves(
    collect, fake_get, collection
):
    routes = collection | {
        TARGETS: active(ROUTER_UP, target("narwhal-router", "10.0.0.2:8000", "down"), ENGINE_UP),
        "http://10.0.0.9:8080/narwhal/targets": collection[ENGINES],
        QUERY: ready(("10.0.0.1:8000", "1"), ("10.0.0.2:8000", "1")),
    }

    [warning] = collect(PAIR, fake_get(routes))

    assert "10.0.0.2:8000 reports down" in warning


def test_wait_collection_fails_when_every_router_of_a_pair_is_down(collect, fake_get):
    down = [target("narwhal-router", f"10.0.0.{n}:8000", "down") for n in (1, 2)]

    with pytest.raises(StartupError, match="every router target is down"):
        collect(PAIR, fake_get({TARGETS: active(*down)}))


@pytest.mark.parametrize(
    ("routes", "cause"),
    [
        pytest.param({TARGETS: (500, "")}, "HTTP 500", id="targets-status"),
        pytest.param(
            {TARGETS: active(target("narwhal-router", "10.0.0.1:8000", "down"))},
            "reports down",
            id="router-down",
        ),
        pytest.param(
            {ENGINES: partial(refusal, STANDBY)},
            r"HTTP 503: standby \(lease_held\)",
            id="standby",
        ),
        pytest.param(
            {TARGETS: active(ROUTER_UP, target("engines", "10.0.1.1:8000", "down", iid="e0"))},
            "engine target e0 reports down",
            id="engine-down",
        ),
        pytest.param(
            {TARGETS: active(ROUTER_UP, ENGINE_UP, ENGINE_UP)}, "more than once", id="duplicate"
        ),
        pytest.param({TARGETS: active(ROUTER_UP)}, "engine targets use {}", id="missing-engine"),
        pytest.param({QUERY: ready()}, "returned 0 series", id="no-ready-series"),
        pytest.param({QUERY: ready(("10.0.0.1:8000", "0"))}, "0 routers", id="no-ready-router"),
    ],
)
def test_wait_collection_times_out_naming_the_failed_check(
    collect, single_router, fake_get, collection, routes, cause
):
    with pytest.raises(StartupError, match=rf"collection exceeded 1s: .*{cause}"):
        collect(single_router, fake_get(collection | routes))


GPU = "GPU-00000000-0000-0000-0000-00000000000a"
GPU_CONTRACT = load_contract(["http://10.0.0.1:8000"], gpus=[f"e0={GPU}@http://10.0.1.1:9400"])
GPU_QUERY = f"{QUERY}?{urllib.parse.urlencode({'query': GPU_SERIES_QUERY})}"


def gpu_routes(collection, health="up", reported=(GPU,)) -> dict:
    """Routes of a Prometheus that also scrapes one engine GPU target."""
    gpu = target("gpus", "10.0.1.1:9400", health, iid="e0", engine_gpu=GPU)
    rows = collection[TARGETS][1]["data"]["activeTargets"]
    result = [{"metric": {"UUID": uuid}, "value": [0, "1"]} for uuid in reported]
    return collection | {
        TARGETS: active(*rows, gpu),
        GPU_QUERY: (200, {"data": {"result": result}}),
    }


def test_wait_collection_returns_no_warning_for_a_reporting_gpu(collect, fake_get, collection):
    assert collect(GPU_CONTRACT, fake_get(gpu_routes(collection))) == []


@pytest.mark.parametrize(
    ("health", "reported", "warning"),
    [
        ("down", (), f"GPU target e0 {GPU} on 10.0.1.1:9400 reports down"),
        ("up", (), f"omits the utilization of GPU {GPU} of engine e0"),
    ],
    ids=["down", "no-series"],
)
def test_wait_collection_warns_about_a_gpu_without_readings(
    collect, fake_get, collection, health, reported, warning
):
    [found] = collect(GPU_CONTRACT, fake_get(gpu_routes(collection, health, reported)))

    assert warning in found


@pytest.mark.parametrize(
    "body",
    [{}, {"data": {}}, {"data": ["result"]}, {"data": {"result": [None, {"metric": None}]}}],
    ids=["no-data", "no-result", "data-list", "not-a-series"],
)
def test_wait_collection_warns_about_an_unreadable_gpu_series_answer(
    collect, fake_get, collection, body
):
    [found] = collect(GPU_CONTRACT, fake_get(gpu_routes(collection) | {GPU_QUERY: (200, body)}))

    assert "omits the utilization" in found


def test_wait_collection_skips_a_gpu_target_without_labels(collect, fake_get, collection):
    routes = gpu_routes(collection)
    rows = routes[TARGETS][1]["data"]["activeTargets"]
    routes[TARGETS] = active(*rows, {"scrapePool": "gpus", "health": "up", "labels": None})

    assert collect(GPU_CONTRACT, fake_get(routes)) == []


def test_wait_collection_skips_the_gpu_query_without_gpus(
    collect, fake_get, collection, single_router
):
    get = fake_get(collection)

    collect(single_router, get)

    assert GPU_QUERY not in get.urls


def test_wait_collection_waits_for_the_first_gpu_scrape(collect, fake_get, collection):
    with pytest.raises(StartupError, match=f"yet to scrape GPU targets {GPU}"):
        collect(GPU_CONTRACT, fake_get(gpu_routes(collection, "unknown")))


def test_wait_collection_waits_for_every_gpu_target(collect, fake_get, collection):
    with pytest.raises(StartupError, match="has GPU targets for"):
        collect(GPU_CONTRACT, fake_get(collection))


@pytest.mark.parametrize("status", [400, 503])
def test_wait_collection_names_a_failed_gpu_series_query(collect, fake_get, collection, status):
    routes = gpu_routes(collection) | {GPU_QUERY: (status, {"status": "error"})}

    with pytest.raises(StartupError, match=f"GPU series query returned HTTP {status}"):
        collect(GPU_CONTRACT, fake_get(routes))


def test_wait_collection_refuses_a_gpu_target_outside_the_contract(collect, fake_get, collection):
    routes = gpu_routes(collection)
    status, body = routes[TARGETS]
    other = target("gpus", "10.0.1.1:9400", "up", iid="e0", engine_gpu=GPU.replace("a", "b"))
    routes[TARGETS] = (status, {"data": {"activeTargets": [*body["data"]["activeTargets"], other]}})

    with pytest.raises(StartupError, match="has GPU targets for"):
        collect(GPU_CONTRACT, fake_get(routes))


@pytest.mark.slow
@pytest.mark.parametrize("name", ["DCGM_FI_DEV_GPU_UTIL_RATIO", "DCGM_FI_DEV_GPU_UTIL"])
def test_the_gpu_series_query_names_each_reporting_gpu(tmp_path, promtool, name):
    labels = f'job="gpus",gpu="0",UUID="{GPU}",modelName="NVIDIA B200",iid="e0"'
    case = {
        "interval": "15s",
        "input_series": [{"series": f"{name}{{{labels}}}", "values": "0.5x8"}],
        "promql_expr_test": [
            {
                "expr": GPU_SERIES_QUERY,
                "eval_time": "1m",
                "exp_samples": [{"labels": f'{{UUID="{GPU}"}}', "value": 1}],
            }
        ],
    }
    (tmp_path / "test.yml").write_text(yaml.safe_dump({"rule_files": [], "tests": [case]}))

    checked = promtool("test", "rules", "test.yml", folder=tmp_path)

    assert checked.returncode == 0, checked.stdout.decode() + checked.stderr.decode()
