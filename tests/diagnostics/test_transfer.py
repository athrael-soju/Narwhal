"""Tests for the HCA gate and the consume gate."""

from __future__ import annotations

import pytest

from narwhal.diagnostics.check.report import Report
from narwhal.diagnostics.check.transfer import gate_consume, gate_hca
from narwhal.engines.client import FIRST_OUTPUT_DETAIL, EngineError
from narwhal.engines.stream import SseEvent


def hca(host: str | None = "node-a", counter: int | None = 10, **fields) -> dict:
    """HCA counter reading published by an attestation sidecar."""
    answer = {"device": "mlx5_0", "port": 1, "boot_id": "boot-1", "port_xmit_data": counter}
    return answer | ({} if host is None else {"host": host}) | fields


UNREADABLE = {"counter": None, "counter_error": "Permission denied"}
MISSING = {"counter": None, "counter_missing": True, "counter_error": "No such file"}


@pytest.mark.parametrize(
    ("p0", "d0", "counted", "failed", "unchecked"),
    [
        pytest.param(hca(), 404, {"p0"}, None, [], id="counted"),
        pytest.param(hca(**MISSING), hca(), {"d0"}, None, ["p0"], id="missing"),
        pytest.param(hca(**UNREADABLE), hca(), {"d0"}, "p0 HCA mlx5_0:1 counters", [], id="error"),
        pytest.param(hca(None, **UNREADABLE), hca(None), {"d0"}, "KV with d0", [], id="same-boot"),
        pytest.param(hca(**UNREADABLE), hca("node-b"), {"d0"}, None, [], id="no-peer"),
        pytest.param(500, 404, set(), "p0 HCA counters", [], id="sidecar-error"),
    ],
)
@pytest.mark.anyio
async def test_hca_requires_counters_where_a_same_host_peer_takes_kv(
    load_fleet, fleet, transport, p0, d0, counted, failed, unchecked
):
    sidecars = {f"engines.{n}.attestation_url": f"http://{i}-side/x" for n, i in enumerate("pd")}
    cfg = load_fleet(fleet, sidecars)
    rep = Report()

    found = await gate_hca(
        cfg, {"p0", "d0"}, rep, transport({"p-side/v1/hca": p0, "d-side/v1/hca": d0})
    )

    assert set(found) == counted
    assert [failed in line for line in rep.failed] == ([] if failed is None else [True])
    assert rep.hca_unchecked == unchecked


@pytest.mark.anyio
async def test_consume_skips_when_fewer_than_two_engines_produced_a_handoff(
    load_fleet, fleet, engine_client
):
    rep = Report()

    await gate_consume(load_fleet(fleet), {"p0", "d0"}, {"p0": None}, engine_client, rep, mesh=True)

    assert rep.skipped == ["consume: fewer than two engines produced a handoff"]


class SlowFirstClient:
    """Fake engine client that exceeds the first-token deadline on each consumer's first handoff."""

    def __init__(self) -> None:
        self.kv = type("Kv", (), {"concurrent": False})()
        self.decoded: list[tuple[str, float | None]] = []
        self.served: set[str] = set()

    async def start_handoff(self, url, endpoint, body, headers, producer=None):
        """Prefill leg, which always succeeds."""
        return object()

    async def decode_handoff(
        self, handoff, url, endpoint, body, headers, first_token_timeout_s=None, **_
    ):
        """Decode leg, which misses a deadline on a consumer's first handoff."""
        self.decoded.append((url, first_token_timeout_s))
        if url not in self.served and first_token_timeout_s is not None:
            raise EngineError("decode", url, 504, FIRST_OUTPUT_DETAIL)
        self.served.add(url)
        yield [SseEvent("data: x", {"choices": [{"text": "a"}]})]


@pytest.mark.anyio
async def test_consume_warms_each_consumer_before_its_handoff_meets_the_deadline(load_fleet, fleet):
    cfg = load_fleet(fleet)
    client = SlowFirstClient()
    rep = Report()

    await gate_consume(cfg, {"p0", "d0"}, {"p0": None, "d0": None}, client, rep, mesh=True)

    consumers = [url for url, timeout in client.decoded if timeout is None]
    assert consumers
    assert len(consumers) == len(set(consumers))
    assert all(timeout is not None for _, timeout in client.decoded[1::2])
    assert rep.failed == []
