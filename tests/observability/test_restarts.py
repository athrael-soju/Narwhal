"""Tests for the restart counts read from Docker and the kubelet."""

from __future__ import annotations

import pytest

from narwhal.observability.metrics.families import values
from narwhal.observability.restarts import (
    CACHE_S,
    CONTAINER_ENV,
    Cached,
    docker_restarts,
    pod_restarts,
    render_restarts,
    supervisor,
)

INSPECT = ["docker", "inspect", "--format", "{{.RestartCount}}", "narwhal-router"]


def test_docker_restarts_reads_the_container_restart_count(fp):
    fp.register(INSPECT, stdout="3\n")

    assert docker_restarts("narwhal-router") == 3


@pytest.mark.parametrize(
    "answer",
    [{"returncode": 1, "stderr": "No such object"}, {"stdout": "<no value>"}],
    ids=["missing-container", "not-a-number"],
)
def test_docker_restarts_is_none_when_docker_reports_no_count(fp, answer):
    fp.register(INSPECT, **answer)

    assert docker_restarts("narwhal-router") is None


def test_docker_restarts_is_none_without_docker(fp):
    def missing(process) -> None:
        raise FileNotFoundError("docker")

    fp.register(INSPECT, callback=missing)

    assert docker_restarts("narwhal-router") is None


def test_pod_restarts_reads_each_named_container_status():
    pod = {
        "status": {
            "containerStatuses": [
                {"name": "engine", "restartCount": 2},
                {"name": "sidecar"},
                {"restartCount": 9},
            ]
        }
    }

    assert pod_restarts(pod) == {"engine": 2, "sidecar": 0}
    assert pod_restarts({"status": {"containerStatuses": None}}) == {}


def test_a_cached_reading_refreshes_only_after_the_cache_period(clock):
    readings = iter([{"router": 1}, {"router": 2}])
    cached = Cached(lambda: next(readings), clock=clock)

    first = cached()
    clock.sleep(CACHE_S - 1)
    within = cached()
    clock.sleep(1)

    assert (first, within, cached()) == ({"router": 1}, {"router": 1}, {"router": 2})


def test_a_failed_reading_reports_no_counts(clock):
    def fail() -> dict[str, int]:
        raise RuntimeError("kubelet unreachable")

    assert Cached(fail, clock=clock)() == {}


def test_supervisor_is_none_when_no_container_is_named(monkeypatch):
    monkeypatch.delenv(CONTAINER_ENV, raising=False)

    assert supervisor("router") is None


def test_supervisor_reports_the_named_container_restarts_under_the_process(fp, monkeypatch):
    monkeypatch.setenv(CONTAINER_ENV, "narwhal-router")
    fp.register(INSPECT, stdout="4")
    fp.register(INSPECT, returncode=1)

    assert supervisor("router")() == {"router": 4}
    assert supervisor("router")() == {}


def test_render_restarts_exports_kubelet_counts_only_when_given():
    supervised = [s for f in render_restarts({"sidecar": 1}) for s in f.samples]
    both = [s for f in render_restarts({"sidecar": 1}, {"engine": 5}) for s in f.samples]

    assert values(supervised, "narwhal_supervisor_restarts", {"process": "sidecar"}) == [1]
    assert values(supervised, "narwhal_kubelet_restarts") == []
    assert values(both, "narwhal_kubelet_restarts", {"container": "engine"}) == [5]
