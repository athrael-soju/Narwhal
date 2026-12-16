"""Tests for the identity readers and KV leases of each backend."""

from __future__ import annotations

import json

import pytest

from narwhal.backends import load
from narwhal.backends.vllm.identity import parse_process_start

METRICS = "# HELP process_start_time_seconds Start.\nprocess_start_time_seconds 1700000000.5\n"


def identity(name):
    """Identity reader of a backend."""
    return load(name).identity


def attestation(*args, **launch):
    """Attestation payload with launch arguments."""
    return {"launch": {"args": list(args), **launch}}


@pytest.mark.anyio
async def test_vllm_identity_reads_the_version_and_the_metrics_process_start(engine_client):
    seen = []
    routes = {"/version": {"version": " 0.30.0 "}, "/metrics": METRICS}
    async with engine_client(routes, seen) as client:
        found = await identity("vllm").read(
            client, "http://e0:8000/", {"Authorization": "Bearer k"}
        )

    assert (found.version, found.process_start_time_seconds) == ("0.30.0", 1700000000.5)
    assert all(request.headers["Authorization"] == "Bearer k" for request in seen)


@pytest.mark.anyio
async def test_vllm_process_start_reads_metrics_with_no_credential(engine_client):
    seen = []
    async with engine_client({"/metrics": METRICS}, seen) as client:
        start = await identity("vllm").process_start(client, "http://e0:8000")

    assert start == 1700000000.5
    assert "Authorization" not in seen[0].headers


@pytest.mark.parametrize(
    "metrics",
    ["", "process_start_time_seconds 0\n", "process_start_time_seconds +Inf\n"],
    ids=["missing", "zero", "infinite"],
)
def test_parse_process_start_rejects_a_missing_or_invalid_start(metrics):
    with pytest.raises(ValueError, match="process_start_time_seconds"):
        parse_process_start(metrics)


def nixl_launch(lease=None, connector="NixlConnector", flag="--kv-transfer-config"):
    """Attestation of a vLLM launch with a NIXL connector configuration."""
    extra = {} if lease is None else {"kv_lease_duration": lease}
    config = json.dumps({"kv_connector": connector, "kv_connector_extra_config": extra})
    return attestation(flag + config) if flag.endswith("=") else attestation(flag, config)


@pytest.mark.parametrize(
    ("payload", "lease"),
    [
        pytest.param(nixl_launch(30), 30, id="separate"),
        pytest.param(nixl_launch(12, flag="--kv-transfer-config="), 12, id="joined"),
        pytest.param(nixl_launch(), None, id="no-lease"),
        pytest.param(nixl_launch(0), None, id="zero"),
        pytest.param(nixl_launch(True), None, id="boolean"),
        pytest.param(nixl_launch(30, "Other"), None, id="other-connector"),
        pytest.param(attestation("--kv-transfer-config", "{"), None, id="invalid-json"),
        pytest.param(attestation("--kv-transfer-config", "[]"), None, id="not-object"),
        pytest.param(nixl_launch(30, flag="--model"), None, id="no-flag"),
    ],
)  # fmt: skip
def test_vllm_kv_lease_reads_the_nixl_lease_from_the_attested_launch(payload, lease):
    assert identity("vllm").kv_lease(payload) == lease


@pytest.mark.parametrize(
    ("name", "flag"),
    [
        ("vllm", "--max-num-seqs"),
        ("sglang", "--max-running-requests"),
        ("trtllm", "--max_batch_size"),
        ("llamacpp", "--parallel"),
    ],
)
@pytest.mark.parametrize(("value", "limit"), [("16", 16), ("0", None), ("x", None)])
def test_sequence_limit_reads_the_backends_attested_flag(name, flag, value, limit):
    assert identity(name).sequence_limit(attestation(flag, value)) == limit


@pytest.mark.parametrize(
    ("launch", "limit"),
    [
        ({"args": ["--max-running-requests", "256"], "max_running_requests": 59}, 59),
        ({"args": ["--max-running-requests", "8"], "max_running_requests": 59}, 8),
        ({"args": ["--max-running-requests", "256"]}, 256),
        ({"args": ["--max-running-requests", "256"], "max_running_requests": True}, 256),
        ({"args": ["--max-running-requests", "256"], "max_running_requests": 0}, 256),
        ({"args": [], "max_running_requests": 59}, 59),
        ({"args": ["--max-running-requests", "256"], "max_running_requests": 1}, 1),
    ],
    ids=["served-lower", "flag-lower", "unrecorded", "boolean", "zero", "no-flag", "one"],
)
def test_sglang_takes_the_lower_sequence_limit(launch, limit):
    assert identity("sglang").sequence_limit({"launch": launch}) == limit


@pytest.mark.parametrize(
    ("name", "path", "payload"),
    [
        ("sglang", "/server_info", {"version": "0.5.23", "api_key": "k"}),
        ("trtllm", "/version", {"version": "0.5.23"}),
        ("llamacpp", "/props", {"build_info": "0.5.23"}),
    ],
)
@pytest.mark.anyio
async def test_host_start_identity_pairs_the_engine_version_with_the_host_process_start(
    engine_client, name, path, payload
):
    async with engine_client({path: payload}) as client:
        found = await identity(name).read(client, "http://e0:8000", process_start=12.5)

    assert (found.version, found.process_start_time_seconds) == ("0.5.23", 12.5)


@pytest.mark.parametrize("name", ["sglang", "trtllm", "llamacpp"])
@pytest.mark.anyio
async def test_host_start_identity_requires_the_process_start_from_the_host(engine_client, name):
    async with engine_client({}) as client:
        with pytest.raises(ValueError, match="process start"):
            await identity(name).read(client, "http://e0:8000")


def trtllm_launch(transceiver, *args):
    """Attestation of a TensorRT-LLM launch with a transceiver configuration."""
    config = json.dumps({"cache_transceiver_config": transceiver})
    return attestation(*args, config_files={"engine.json": config})


@pytest.mark.parametrize(
    ("payload", "lease"),
    [
        pytest.param(trtllm_launch({"kv_transfer_timeout_ms": 45000}, "--config", "/h/engine.json"),
                     45, id="named-file"),
        pytest.param(trtllm_launch({}, "--config"), 60, id="engine-default"),
        pytest.param(trtllm_launch({"kv_transfer_timeout_ms": 1500}), None, id="below-two-seconds"),
        pytest.param(trtllm_launch({"kv_transfer_timeout_ms": "60000"}), None, id="string-timeout"),
        pytest.param(trtllm_launch([]), None, id="no-transceiver"),
        pytest.param(attestation(config_files={"engine.json": "{"}), None, id="invalid-json"),
        pytest.param(attestation("--config", "/h/engine.json"), None, id="no-files"),
        pytest.param(attestation(config_files={"a.json": "", "b.json": ""}), None, id="two-files"),
    ],
)  # fmt: skip
def test_trtllm_kv_lease_is_the_transfer_timeout_of_the_attested_configuration(payload, lease):
    assert identity("trtllm").kv_lease(payload) == lease


@pytest.mark.parametrize("name", ["sglang", "llamacpp"])
def test_backends_without_a_producer_lease_report_none(name):
    assert identity(name).kv_lease(nixl_launch(30)) is None
