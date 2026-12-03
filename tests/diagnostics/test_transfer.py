"""Tests for the HCA gate and the consume gate."""

from __future__ import annotations

import pytest

from narwhal.diagnostics.check.report import Report
from narwhal.diagnostics.check.transfer import gate_consume, gate_hca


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
