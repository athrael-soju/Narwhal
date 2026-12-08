"""Tests for the router view of the prefix cache blocks on each engine."""

from __future__ import annotations

from dataclasses import replace

import httpx
import pytest

from narwhal.config import EngineSpec
from narwhal.runtime.residency import ResidencySubscriptions

A, B, C = bytes([1]) * 4, bytes([2]) * 4, bytes([3]) * 4
SIDECAR = "http://e0:8010"


def snapshot(sequence=5, epoch="ep-1", blocks=(A, B)) -> dict:
    """Residency snapshot of a sidecar with one group of blocks."""
    return {
        "epoch": epoch,
        "process_start_time_seconds": 1500.0,
        "sequence": sequence,
        "block_size": 16,
        "known": True,
        "reason": "synchronized",
        "groups": [
            {"group": "0", "kind": "full_attention", "identities": [b.hex() for b in blocks]}
        ],
    }


def events(changes, epoch="ep-1") -> dict:
    """Residency events answer of a sidecar."""
    return {"epoch": epoch, "block_size": 16, "changes": changes}


def change(sequence, stored=(), removed=(), cleared=False) -> dict:
    """One cache change of group 0."""
    delta = {"stored": [b.hex() for b in stored], "removed": [b.hex() for b in removed]}
    return {"sequence": sequence, "cleared": cleared, "groups": {"0": delta}}


class Sidecar:
    """Fake attestation sidecar that serves scripted answers and records the paths."""

    def __init__(self) -> None:
        self.answers: list[httpx.Response | Exception] = []
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Serve the next scripted answer and record the path."""
        self.paths.append(request.url.path)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def sidecar() -> Sidecar:
    """Fake sidecar with no answers scripted."""
    return Sidecar()


@pytest.fixture
def sidecar_client(sidecar):
    """HTTP client whose requests reach the fake sidecar."""
    return httpx.AsyncClient(transport=httpx.MockTransport(sidecar))


@pytest.fixture
def spec() -> EngineSpec:
    """Engine e0 with an attestation sidecar."""
    return EngineSpec("e0", "http://e0:8000", attestation_url=f"{SIDECAR}/v1/attestation")


@pytest.fixture
def views(spec) -> ResidencySubscriptions:
    """Residency views of engine e0."""
    return ResidencySubscriptions([spec])


def test_a_new_engine_starts_cold(views):
    assert views.snapshot()["e0"] == {
        "known": False,
        "reason": "not yet synchronized",
        "epoch": None,
        "sequence": None,
        "block_size": None,
        "resident_blocks": {},
        "resyncs": 0,
    }
    assert views.view("e0").cached_prefix_blocks([A]) == 0


@pytest.mark.anyio
async def test_refresh_takes_a_snapshot_and_prices_the_resident_prefix(
    views, sidecar, sidecar_client
):
    sidecar.answers.append(httpx.Response(200, json=snapshot()))

    await views.refresh(sidecar_client)

    assert sidecar.paths == ["/v1/residency"]
    assert views.snapshot()["e0"]["resident_blocks"] == {"0": 2}
    assert views.block_sizes() == {16}
    cached, sequences, matched = views.match({16: [A, B, C]})
    assert (cached, sequences, matched) == ({"e0": 32}, {"e0": 5}, {16: [A, B]})
    assert views.match({16: [A]}, engines=["other"]) == ({}, {}, {})


@pytest.mark.anyio
async def test_refresh_follows_ordered_changes_after_a_snapshot(views, sidecar, sidecar_client):
    sidecar.answers += [
        httpx.Response(200, json=snapshot()),
        httpx.Response(200, json=events([change(6, stored=[C], removed=[B])])),
    ]

    await views.refresh(sidecar_client)
    await views.refresh(sidecar_client)

    view = views.view("e0")
    assert (view.sequence, view.resyncs) == (6, 1)
    assert view.groups["0"][2] == {A, C}
    assert sidecar.paths[-1] == "/v1/residency/events"


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(httpx.Response(410), id="changes-expired"),
        pytest.param(httpx.Response(200, json=events([], epoch="ep-2")), id="new-epoch"),
        pytest.param(httpx.Response(200, json=events([change(8)])), id="sequence-gap"),
    ],
)
@pytest.mark.anyio
async def test_refresh_takes_a_new_snapshot_after_lost_changes(
    views, sidecar, sidecar_client, answer
):
    sidecar.answers += [
        httpx.Response(200, json=snapshot()),
        answer,
        httpx.Response(200, json=snapshot(sequence=9, blocks=[C])),
    ]

    await views.refresh(sidecar_client)
    await views.refresh(sidecar_client)

    view = views.view("e0")
    assert (view.sequence, view.resyncs, view.groups["0"][2]) == (9, 2, {C})


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        pytest.param(httpx.Response(404), "engine does not publish cache events", id="no-events"),
        pytest.param(httpx.Response(500), "residency refresh failed: HTTP 500", id="server-error"),
        pytest.param(
            httpx.ConnectError("down"), "residency refresh failed: ConnectError", id="down"
        ),
    ],
)
@pytest.mark.anyio
async def test_a_failed_refresh_leaves_the_engine_cold_with_a_reason(
    views, sidecar, sidecar_client, answer, reason
):
    sidecar.answers += [httpx.Response(200, json=snapshot()), answer]
    await views.refresh(sidecar_client)
    sidecar.answers.insert(0, httpx.Response(410))

    await views.refresh(sidecar_client)

    assert (views.view("e0").known, views.view("e0").reason) == (False, reason)


@pytest.mark.anyio
async def test_an_engine_without_a_sidecar_stays_cold(sidecar_client):
    views = ResidencySubscriptions([EngineSpec("e1", "http://e1:8000")])

    await views.refresh(sidecar_client)

    assert views.view("e1").reason == "engine has no attestation sidecar"


@pytest.mark.anyio
async def test_sync_drops_a_removed_engine_and_restarts_a_replaced_one(
    views, spec, sidecar, sidecar_client
):
    sidecar.answers.append(httpx.Response(200, json=snapshot()))
    await views.refresh(sidecar_client)

    views.sync([replace(spec, url="http://e0:9000"), EngineSpec("e1", "http://e1:8000")])

    assert sorted(views.views) == ["e0", "e1"]
    assert not views.view("e0").known
    views.sync([EngineSpec("e1", "http://e1:8000")])
    assert sorted(views.views) == ["e1"]
