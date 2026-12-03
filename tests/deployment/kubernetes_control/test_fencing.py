"""Tests for the writes refused once the controller Lease is lost."""

from __future__ import annotations

import httpx2
import pytest

from narwhal.deployment.kubernetes.controller.fencing import (
    FencedCluster,
    LeaseLost,
    fenced_client,
)
from narwhal.runtime.kubernetes_api import CONFIG_MAP, Connection

from .conftest import FakeApi, FakeLease


@pytest.fixture
def sent():
    """List of the HTTP methods sent."""
    return []


@pytest.fixture
def make_client(sent):
    """Factory for a fenced client on a mock transport that records each lost Lease."""

    def answer(request):
        sent.append(request.method)
        return httpx2.Response(200, json={"metadata": {"name": "settings"}})

    def make(lease):
        lost = []
        client = fenced_client(
            Connection("http://api.example.com", "narwhal"),
            lease,
            timeout_s=1.0,
            lost=lambda: lost.append(True),
            transport=httpx2.MockTransport(answer),
            sleep=lambda seconds: None,
        )
        client.lost = lost
        return client

    return make


def test_a_fenced_client_writes_while_the_lease_is_valid(make_client, sent):
    client = make_client(FakeLease())

    client.create(CONFIG_MAP, {"metadata": {"name": "settings"}})

    assert sent == ["POST"]


def test_a_fenced_client_refuses_a_write_once_the_lease_is_lost(make_client, sent):
    client = make_client(FakeLease(is_valid=False))

    with pytest.raises(LeaseLost, match="configmaps"):
        client.create(CONFIG_MAP, {"metadata": {"name": "settings"}})

    assert sent == []
    assert client.lost == [True]


def test_a_fenced_client_reads_once_the_lease_is_lost(make_client, sent):
    client = make_client(FakeLease(is_valid=False))

    assert client.get(CONFIG_MAP, "settings")["metadata"]["name"] == "settings"
    assert sent == ["GET"]


def test_fenced_cluster_reads_through_the_client_and_writes_through_the_writer():
    reader, writer = FakeApi(), FakeApi()
    reader.put(CONFIG_MAP, {"metadata": {"name": "settings"}})
    cluster = FencedCluster(reader, writer)  # type: ignore[arg-type]

    cluster.create(CONFIG_MAP, {"metadata": {"name": "made"}})
    cluster.apply(CONFIG_MAP, {"metadata": {"name": "applied"}})
    cluster.patch(CONFIG_MAP, "made", [{"op": "add", "path": "/data", "value": {"a": "1"}}])
    cluster.delete(CONFIG_MAP, "applied")

    assert cluster.get(CONFIG_MAP, "settings") is not None
    assert [verb for verb, _, _ in writer.writes] == ["create", "apply", "patch", "delete"]
    assert reader.writes == []
