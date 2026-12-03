"""Tests for the direct engine set values and the measurement of nominal figures."""

from __future__ import annotations

import functools

import httpx
import pytest

from narwhal.backends import load as load_backend
from narwhal.deployment.provision.direct_engine_set import direct_values, fleet_engines
from narwhal.deployment.provision.direct_start import measure

RUNTIME = {"slots": 2, "context_tokens": 4096}
FLEET = {
    "model": "test-model",
    "engines": [{"iid": "n1", "url": "http://n1:8080"}, {"iid": "n2", "url": "http://n2:8080"}],
}


def values(count=4, cpu="4"):
    """Direct engine set values of a llama.cpp fleet."""
    return direct_values(
        backend="llamacpp",
        runtime=RUNTIME,
        binary="/opt/llama/llama-server",
        model_file="m.gguf",
        served_name="test-model",
        count=count,
        image="llama@sha256:" + "1" * 64,
        resources={"limits": {"cpu": cpu, "memory": "8Gi"}},
        model_volume={"persistentVolumeClaim": {"claimName": "models"}},
        shared={"claimName": "shared"},
        namespace="narwhal",
    )


def test_direct_values_bind_each_engine_to_its_pod_address_and_cpus():
    found = values()

    command = found["command"]
    assert command[command.index("--host") + 1] == "$(NARWHAL_POD_IP)"
    assert command[command.index("--threads") + 1] == "4"
    assert command[command.index("--model") + 1] == "/model/m.gguf"
    assert found["env"] == [{"name": "LD_LIBRARY_PATH", "value": "/opt/llama"}]


@pytest.mark.parametrize(
    ("count", "cpu", "match"),
    [(1, "4", "at least two engines"), (2, "500m", "whole CPUs")],
    ids=["one-engine", "millicores"],
)
def test_direct_values_refuse_a_fleet_they_cannot_start(count, cpu, match):
    with pytest.raises(ValueError, match=match):
        values(count, cpu)


def test_fleet_engines_make_the_first_half_prefill():
    engines = fleet_engines(values(count=3))

    assert [(engine["iid"], engine["role"]) for engine in engines] == [
        ("n1", "prefill"),
        ("n2", "decode"),
        ("n3", "decode"),
    ]
    assert engines[0]["url"] == "http://engine-1.engines.narwhal.svc.cluster.local:8080"


@pytest.fixture
def engines(monkeypatch):
    """Fake engines that answer the measurement requests with fixed timings."""
    timings = {"n1": [2.0, 4.0], "n2": [10.0, 10.0]}

    def reply(request):
        if not timings[request.url.host]:
            return httpx.Response(500)
        prompt = timings[request.url.host].pop()
        return httpx.Response(
            200, json={"timings": {"prompt_per_token_ms": prompt, "predicted_per_token_ms": 20.0}}
        )

    client = functools.partial(httpx.Client, transport=httpx.MockTransport(reply))
    monkeypatch.setattr(httpx, "Client", client)
    return timings


def test_measure_averages_the_figures_of_each_engines_concurrent_requests(engines):
    figures = measure(load_backend("llamacpp").direct_start(), FLEET, RUNTIME)

    assert figures["n1"].prefill_token_s == pytest.approx(0.003)
    assert figures["n2"].token_interval_s == pytest.approx(0.02)
    assert figures["n2"].kv_capacity_tokens == 8192


def test_measure_fails_when_an_engine_refuses_a_request(engines):
    engines["n2"].pop()

    with pytest.raises(httpx.HTTPStatusError):
        measure(load_backend("llamacpp").direct_start(), FLEET, RUNTIME)
