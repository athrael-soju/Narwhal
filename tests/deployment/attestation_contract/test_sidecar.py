"""Tests for the sidecar arguments, the attestation URL and the pod checks."""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path

import pytest

from narwhal.deployment.attestation_contract import document, sidecar
from narwhal.engines.pod_identity import PodIdentityError

from .conftest import IMAGE_ID, POD_UID, STARTED_S

HCA_ENV = "UCX_TLS=rc,cuda_copy\nUCX_SHM_DEVICES=none\nUCX_NET_DEVICES=mlx5_0:1\n"


def test_residency_arguments_follow_the_kv_events_the_check_saw():
    plan = {"kv_events": {"socket_dir": "/run/kv"}, "args": ["--served-model-name", "served"]}

    found = sidecar.residency_arguments(
        plan, {"prefix_caching": True, "kv_events": True}, Path("/narwhal-state")
    )

    assert found == [
        *("--kv-events", "/run/kv", "--model", "served"),
        *("--residency-state", "/narwhal-state/residency-state.msgpack"),
    ]
    assert sidecar.residency_arguments(plan, {"prefix_caching": False}, Path("/s")) == []


def test_attestation_url_reads_the_role_variable_or_the_pod_plan(monkeypatch):
    monkeypatch.setenv("NARWHAL_NODE_2_ATTESTATION_URL", "http://10.0.0.2:8010/v1/attestation")
    pinned = {"role": "engine-1", "backend": "kubernetes"}
    pinned["attestation_url"] = "http://10.1.0.7:8020/v1/attestation"

    assert sidecar.attestation_url({"role": "engine-2"})[1:] == ("10.0.0.2", 8010)
    assert sidecar.attestation_url(pinned)[1:] == ("10.1.0.7", 8020)


@pytest.mark.parametrize(
    ("plan", "named"),
    [
        ({"role": "router"}, "invalid engine role"),
        ({"role": "engine-3"}, "NARWHAL_NODE_3_ATTESTATION_URL"),
    ],
    ids=["role", "unset"],
)
def test_attestation_url_refuses_a_plan_without_a_sidecar_route(monkeypatch, plan, named):
    monkeypatch.delenv("NARWHAL_NODE_3_ATTESTATION_URL", raising=False)

    with pytest.raises(ValueError, match=named):
        sidecar.attestation_url(plan)


@pytest.mark.parametrize(
    ("env", "host", "expected"),
    [
        (HCA_ENV, "10.0.0.5", ["--hca", "mlx5_0:1", "--hca-host", "10.0.0.5"]),
        (HCA_ENV, "0.0.0.0", ["--hca", "mlx5_0:1"]),
        (HCA_ENV, "localhost", ["--hca", "mlx5_0:1"]),
        (HCA_ENV.replace("rc,", "rc,cuda_ipc,"), "10.0.0.5", []),
        ("UCX_TLS=tcp\n", "10.0.0.5", []),
    ],
    ids=["named-host", "wildcard", "loopback", "gpu-ipc", "tcp"],
)
def test_hca_arguments_name_the_one_hca_port(launch, env, host, expected):
    run = launch(env=env)

    assert (
        sidecar.hca_arguments(run, json.loads((run / "launch.json").read_text()), None, host)
        == expected
    )


def test_hca_arguments_of_a_pod_name_its_node(launch, engine):
    run = launch(env=HCA_ENV.replace("UCX_NET_DEVICES=mlx5_0:1\n", ""), backend="kubernetes")
    plan = json.loads((run / "launch.json").read_text())

    assert sidecar.hca_arguments(run, plan, engine) == ["--hca", "mlx5_0:1", "--hca-host", "node-a"]
    with pytest.raises(ValueError, match="HCA of its pod"):
        sidecar.hca_arguments(run, plan)


def test_hca_arguments_refuse_an_environment_changed_after_the_plan(launch):
    run = launch()
    (run / "container.env").write_text("UCX_TLS=rc\n")

    with pytest.raises(ValueError, match=r"container\.env differs"):
        sidecar.hca_arguments(run, json.loads((run / "launch.json").read_text()))


def failure(cause: Exception | None) -> PodIdentityError:
    """Pod identity error raised from a cause."""
    try:
        raise PodIdentityError("cannot read the pod") from cause
    except PodIdentityError as error:
        return error


def http_error(code: int) -> urllib.error.HTTPError:
    """HTTP error of the Kubernetes API with a status code."""
    return urllib.error.HTTPError("https://api", code, "status", {}, io.BytesIO())


@pytest.mark.parametrize(
    ("cause", "passes"),
    [
        (http_error(503), True),
        (http_error(429), True),
        (http_error(403), False),
        (urllib.error.URLError("refused"), True),
        (TimeoutError(), True),
        (None, False),
    ],
    ids=["unavailable", "throttled", "forbidden", "unreachable", "timeout", "no-cause"],
)
def test_unreachable_passes_only_failures_on_the_way_to_the_api_server(cause, passes):
    assert sidecar.unreachable(failure(cause)) is passes


RECORDED = {"image_id": IMAGE_ID, "container_id": "c1", "process_start_time_seconds": STARTED_S}


@pytest.mark.parametrize(
    ("image", "started", "count"),
    [
        (IMAGE_ID, STARTED_S + 1, 0),
        ("sha256:" + "e" * 64, STARTED_S, 1),
        (IMAGE_ID, STARTED_S + 5, 1),
        (IMAGE_ID, True, 1),
    ],
    ids=["bound", "other-image", "other-start", "bool-start"],
)
def test_pod_failures_compare_the_attestation_with_the_bound_container(image, started, count):
    payload = {"launch": {"image_id": image}, "engine": {"process_start_time_seconds": started}}

    assert len(sidecar.pod_failures(payload, RECORDED)) == count


def test_checked_pod_returns_the_check_of_this_pod(launch, pod_root, monkeypatch):
    run = launch(checked={"backend": "kubernetes", "pod_uid": POD_UID}, backend="kubernetes")
    (pod_root / "narwhal-hooks").mkdir()
    (pod_root / "narwhal-hooks/launch.json").write_bytes((run / "launch.json").read_bytes())
    monkeypatch.setenv("NARWHAL_POD_UID", POD_UID)

    assert sidecar.checked_pod(run)["pod_uid"] == POD_UID
    monkeypatch.setenv("NARWHAL_POD_UID", "other")
    with pytest.raises(ValueError, match="not this pod other"):
        sidecar.checked_pod(run)
    (pod_root / "narwhal-hooks/launch.json").write_text("{}")
    with pytest.raises(ValueError, match="another launch plan"):
        sidecar.checked_pod(run)


def test_launch_args_drop_the_values_of_per_launch_flags():
    args = ["--port", "8001", "--dtype", "bf16", "--host", "0.0.0.0", "--enforce-eager"]

    kept = document.launch_args(args, frozenset({"--port", "--host"}))

    assert kept == ["--port", "--dtype", "bf16", "--host", "--enforce-eager"]
