"""Test the binding of an engine pod to its container and process."""

from __future__ import annotations

import io
import json
import shutil
import urllib.error

import certifi
import pytest

from narwhal.engines import pod_identity
from narwhal.engines.pod_identity import (
    EngineNotRunning,
    PodIdentityError,
    cgroup_container,
    container_process,
    container_status,
    pod_clock,
    read_identity,
    read_pod,
    service_account_namespace,
)

from .conftest import DIGEST

CID = "c" * 64
IMAGE = f"registry/engine@{DIGEST}"
BOOT = 1_700_000_000
# BOOT is 2023-11-14T22:13:20Z, one second before STARTED_AT.
STARTED_AT = "2023-11-14T22:13:21Z"


@pytest.fixture
def proc(tmp_path, monkeypatch, records):
    """Build a fake /proc and add processes to it."""
    (records / "boot-b1").write_text(str(BOOT))
    root = tmp_path / "proc"
    monkeypatch.setattr(pod_identity, "PROC", root)

    def add(pid: int, parent: int = 0, ticks: int = 0, cgroup: str = f"/x/crio-{CID}") -> None:
        (root / str(pid)).mkdir(parents=True, exist_ok=True)
        (root / str(pid) / "cgroup").write_text(f"0::{cgroup}\n")
        stat = f"{pid} (engine) S {parent} 1 1 {'0 ' * 15}{ticks}\n"
        (root / str(pid) / "stat").write_text(stat)

    return add


def pod(**status) -> dict:
    """Build a running engine pod record with `status` fields replaced."""
    engine = {
        "name": "engine",
        "state": {"running": {"startedAt": STARTED_AT}},
        "containerID": f"containerd://{CID}",
        "image": IMAGE,
        "imageID": f"registry/engine@{DIGEST}",
        "restartCount": 2,
    }
    return {
        "kind": "Pod",
        "metadata": {"name": "p", "uid": "u1"},
        "spec": {
            "shareProcessNamespace": True,
            "nodeName": "n1",
            "containers": [{"name": "engine", "image": IMAGE}],
        },
        "status": {"podIP": "10.0.0.5", "containerStatuses": [engine | status]},
    }


@pytest.fixture
def api(tmp_path, monkeypatch):
    """Make the Kubernetes API answer pod reads with a pod or an error."""
    account = tmp_path / "account"
    account.mkdir()
    (account / "token").write_text("t\n")
    (account / "namespace").write_text("ns\n")
    shutil.copy(certifi.where(), account / "ca.crt")
    monkeypatch.setattr(pod_identity, "SERVICE_ACCOUNT", account)

    def answer(found: dict | int) -> None:
        def urlopen(request, timeout, context):
            if isinstance(found, int):
                raise urllib.error.HTTPError(request.full_url, found, "x", {}, None)
            return io.BytesIO(json.dumps(found).encode())

        monkeypatch.setattr("urllib.request.urlopen", urlopen)

    return answer


@pytest.mark.parametrize(
    "path",
    [
        f"/kubepods/pod1/cri-containerd-{CID}.scope",
        f"/kubepods/crio-{CID}",
        f"/kubepods/pod1/{CID}",
        f"/system.slice/crio-{CID}.scope/container",
    ],
    ids=["containerd", "crio", "cgroupfs", "crun"],
)
def test_cgroup_container_reads_the_runtime_id_from_the_cgroup_path(proc, path):
    proc(10, cgroup=path)

    assert cgroup_container(10) == CID


def test_container_process_finds_the_earliest_first_process_of_the_container(proc):
    proc(10, ticks=50)
    proc(11, parent=10, ticks=60)
    proc(12, ticks=70)
    proc(13, cgroup="/other")

    assert container_process(CID) == (10, 50)


@pytest.mark.parametrize(
    ("ticks", "error", "named"),
    [([], EngineNotRunning, "no process"), ([5, 5], PodIdentityError, "2 first processes")],
    ids=["none", "two"],
)
def test_container_process_needs_one_first_process(proc, ticks, error, named):
    proc(1, cgroup="/other")
    for pid, start in enumerate(ticks, start=10):
        proc(pid, ticks=start)

    with pytest.raises(error, match=named):
        container_process(CID)


def test_a_pod_clock_follows_the_first_process_until_it_ends(proc):
    proc(10, ticks=0)
    clock = pod_clock(CID)

    assert clock() == BOOT
    proc(10, ticks=9)
    with pytest.raises(PodIdentityError, match=r"process 10 .* has ended"):
        clock()


@pytest.mark.parametrize(
    ("status", "error", "named"),
    [
        ({"name": "sidecar"}, EngineNotRunning, "no status"),
        ({"state": {"waiting": {}}}, EngineNotRunning, "not running \\(waiting\\)"),
        ({"containerID": CID}, PodIdentityError, "container ID"),
        ({"imageID": "registry/engine:v1"}, PodIdentityError, "image ID"),
    ],
    ids=["missing", "waiting", "container-id", "image-id"],
)
def test_container_status_rejects_an_engine_that_does_not_bind(status, error, named):
    with pytest.raises(error, match=named):
        container_status(pod(**status), "engine")


@pytest.mark.parametrize(
    ("answer", "named"),
    [(403, "may not get"), (404, "does not exist"), (500, "HTTP 500"), ({"kind": "x"}, "no pod")],
)
def test_read_pod_names_why_the_api_returned_no_pod(api, answer, named):
    api(answer)

    with pytest.raises(PodIdentityError, match=named):
        read_pod("ns", "p")


def test_the_service_account_names_its_namespace(api, tmp_path, monkeypatch):
    assert service_account_namespace() == "ns"

    monkeypatch.setattr(pod_identity, "SERVICE_ACCOUNT", tmp_path / "missing")
    with pytest.raises(PodIdentityError, match="unreadable"):
        service_account_namespace()
    with pytest.raises(PodIdentityError, match="unreadable"):
        read_pod("ns", "p")


def test_read_identity_binds_the_pod_container_and_first_process(api, proc):
    api(pod())
    proc(10, ticks=0)

    found = read_identity("ns", "p", "u1", IMAGE).record()

    assert found["pid"] == 10
    assert found["process_start_time_seconds"] == BOOT
    assert (found["runtime"], found["container_id"], found["image_id"]) == (
        "containerd",
        CID,
        DIGEST,
    )
    assert (found["node"], found["pod_ip"], found["restart_count"]) == ("n1", "10.0.0.5", 2)


@pytest.mark.parametrize(
    ("arguments", "record", "named"),
    [
        (("u2", IMAGE), pod(), "UID u1"),
        (("u1", "registry/engine:v2"), pod(), "image"),
        (("u1", f"registry/engine@sha256:{'b' * 64}"), pod(), "image"),
        (("u1", IMAGE), pod() | {"spec": {"containers": []}}, "shareProcessNamespace"),
        (("u1", IMAGE), pod(state={"running": {"startedAt": "2023-11-14T22:00:00Z"}}), "ended"),
    ],
    ids=["uid", "spec-image", "image-digest", "no-shared-namespace", "later-process"],
)
def test_read_identity_rejects_a_pod_that_does_not_bind(api, proc, arguments, record, named):
    api(record)
    proc(10, ticks=0)

    with pytest.raises(PodIdentityError, match=named):
        read_identity("ns", "p", *arguments)
