"""Tests for the lease-epoch fence of the attestation sidecar and the writes signed for it."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from narwhal.backends.sglang.identity import SglangIdentity
from narwhal.engines.attestation_server import build_app, main
from narwhal.engines.fence import (
    EPOCH_HEADER,
    FENCE_HEADER,
    FENCE_PATH,
    SIGNATURE_HEADER,
    STALE_EPOCH,
    WRITE_PATH,
    FencedWrites,
    FenceGate,
    FenceMark,
    StaleLeaseEpoch,
    announce,
    signed_headers,
)

from ..conftest import ATTESTATION_KEY
from .conftest import STARTED, VERSION, routes

pytestmark = pytest.mark.anyio

KEY = "engine-key"
SWITCH = "/pd_role_switch"
SIDECAR = "http://e0:8010"
ENGINE = "http://e0:8000"


class SglangEngine:
    """Fake SGLang engine that records the role writes it receives."""

    def __init__(self) -> None:
        self.writes: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        """Transport that serves the server information and role switch routes."""

        def switch(request: httpx.Request) -> httpx.Response:
            self.writes.append(request)
            return httpx.Response(200, json={"success": True})

        return routes({"/server_info": {"version": VERSION}, SWITCH: switch})


@pytest.fixture
def fake_engine() -> SglangEngine:
    """Fake SGLang engine."""
    return SglangEngine()


@pytest.fixture
def fence_file(tmp_path):
    """Path of the sidecar's lease fence file."""
    return tmp_path / "lease-fence.json"


@pytest.fixture
def sidecar_app(document, identity, fake_engine, fence_file):
    """Factory of transports to a started SGLang sidecar, fenced unless told otherwise."""

    def make(*, fenced: bool = True) -> httpx.ASGITransport:
        app = build_app(
            document,
            ENGINE,
            identity,
            transport=fake_engine.transport(),
            reader=SglangIdentity(),
            process=lambda: STARTED,
            headers={"authorization": f"Bearer {KEY}"},
            signing_key=ATTESTATION_KEY.encode(),
            attestation_url="http://e0:8010/v1/attestation",
            fence=FenceGate(KEY, FenceMark(fence_file)) if fenced else None,
            write_paths=(SWITCH,),
        )
        return httpx.ASGITransport(app)

    return make


@pytest.fixture
def fenced_sidecar(sidecar_app):
    """Factory of HTTP clients for the sidecar, started again on each call."""

    def make(*, fenced: bool = True) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=sidecar_app(fenced=fenced), base_url=SIDECAR)

    return make


async def raise_fence(client: httpx.AsyncClient, epoch: int, key: str = KEY) -> httpx.Response:
    """Response of the sidecar to a signed raise of its fence."""
    return await client.post(FENCE_PATH, headers=signed_headers(key, FENCE_PATH, epoch, b""))


async def write(client: httpx.AsyncClient, epoch: int, path: str = SWITCH) -> httpx.Response:
    """Response of the sidecar to a signed role write."""
    body = json.dumps({"new_role": "decode"}).encode()
    return await client.post(
        WRITE_PATH + path,
        content=body,
        headers={"content-type": "application/json", **signed_headers(KEY, path, epoch, body)},
    )


async def test_a_write_of_an_older_epoch_is_refused_with_the_stale_code(
    fenced_sidecar, fake_engine
):
    client = fenced_sidecar()
    await raise_fence(client, 3)

    refused = await write(client, 2)

    assert refused.status_code == 409
    assert refused.json()["code"] == STALE_EPOCH
    assert refused.json()["epoch"] == 3
    assert refused.headers[FENCE_HEADER] == "3"
    assert fake_engine.writes == []


@pytest.mark.parametrize("epoch", [3, 4], ids=["current", "newer"])
async def test_a_write_of_the_current_or_a_newer_epoch_reaches_the_engine_and_raises_the_fence(
    fenced_sidecar, fake_engine, fence_file, epoch
):
    client = fenced_sidecar()
    await raise_fence(client, 3)

    passed = await write(client, epoch)

    assert (passed.status_code, passed.json()) == (200, {"success": True})
    assert [request.url.path for request in fake_engine.writes] == [SWITCH]
    assert fake_engine.writes[0].headers["authorization"] == f"Bearer {KEY}"
    assert json.loads(fake_engine.writes[0].content) == {"new_role": "decode"}
    assert json.loads(fence_file.read_text())["epoch"] == epoch


async def test_the_fence_raise_refuses_an_older_epoch_and_answers_the_fence(fenced_sidecar):
    client = fenced_sidecar()

    raised = await raise_fence(client, 5)
    lower = await raise_fence(client, 4)

    assert (raised.status_code, raised.json()) == (200, {"epoch": 5})
    assert (lower.status_code, lower.json()["code"], lower.json()["epoch"]) == (409, STALE_EPOCH, 5)


async def test_the_fence_survives_a_sidecar_restart(fenced_sidecar, fake_engine, fence_file):
    await raise_fence(fenced_sidecar(), 7)

    restarted = fenced_sidecar()
    refused = await write(restarted, 6)

    assert FenceMark(fence_file).epoch == 7
    assert refused.status_code == 409
    assert fake_engine.writes == []


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        pytest.param({}, 400, id="no-epoch"),
        pytest.param(signed_headers("other-key", FENCE_PATH, 9, b""), 401, id="other-key"),
        pytest.param(signed_headers(KEY, FENCE_PATH, 9, b"", clock=lambda: 1.0), 401, id="too-old"),
        pytest.param(signed_headers(KEY, WRITE_PATH, 9, b""), 401, id="other-target"),
    ],
)
async def test_an_unauthenticated_write_cannot_raise_the_fence(
    fenced_sidecar, fence_file, headers, status
):
    response = await fenced_sidecar().post(FENCE_PATH, headers=headers)

    assert response.status_code == status
    assert not fence_file.exists()


async def test_a_signed_write_passes_only_once(fenced_sidecar, fake_engine):
    client = fenced_sidecar()
    body = b"{}"
    headers = {"content-type": "application/json", **signed_headers(KEY, SWITCH, 1, body)}

    first = await client.post(WRITE_PATH + SWITCH, content=body, headers=headers)
    replayed = await client.post(WRITE_PATH + SWITCH, content=body, headers=headers)

    assert (first.status_code, replayed.status_code) == (200, 401)
    assert len(fake_engine.writes) == 1


async def test_the_sidecar_sends_no_write_to_another_engine_route(fenced_sidecar, fake_engine):
    response = await write(fenced_sidecar(), 1, "/v1/completions")

    assert response.status_code == 403
    assert fake_engine.writes == []


async def test_a_sidecar_without_a_fence_answers_404_without_the_fence_header(fenced_sidecar):
    response = await raise_fence(fenced_sidecar(fenced=False), 1)

    assert response.status_code == 404
    assert FENCE_HEADER not in response.headers


class Hosts(httpx.AsyncBaseTransport):
    """Transport that sends each request to the sidecar app or the engine by its port."""

    def __init__(self, sidecar: httpx.AsyncBaseTransport, engine: httpx.AsyncBaseTransport):
        self.sidecar = sidecar
        self.engine = engine
        self.sent: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Response from the app that listens on the request's port."""
        self.sent.append(request)
        target = self.sidecar if request.url.port == 8010 else self.engine
        return await target.handle_async_request(request)


@pytest.fixture
def hosts(sidecar_app, fake_engine):
    """Factory of transports to the sidecar and the fake engine."""

    def make(*, fenced: bool = True) -> Hosts:
        return Hosts(sidecar_app(fenced=fenced), fake_engine.transport())

    return make


def writes(
    inner: httpx.AsyncBaseTransport, epoch: int, unfenced: list[str] | None = None
) -> httpx.AsyncClient:
    """Engine client whose role writes go through the sidecar with an epoch."""
    transport = FencedWrites(
        inner,
        engine=ENGINE,
        sidecar=SIDECAR,
        key=KEY,
        epoch=epoch,
        paths=(SWITCH,),
        on_unfenced=None if unfenced is None else unfenced.append,
    )
    return httpx.AsyncClient(transport=transport, headers={"authorization": f"Bearer {KEY}"})


async def test_fenced_writes_go_through_the_sidecar_without_the_engine_key(hosts, fake_engine):
    transport = hosts()

    async with writes(transport, 2) as client:
        read = await client.get(ENGINE + "/server_info")
        written = await client.post(ENGINE + SWITCH, json={"new_role": "prefill"})

    assert (read.status_code, written.status_code) == (200, 200)
    relayed = transport.sent[1]
    assert (relayed.url.port, relayed.url.path) == (8010, WRITE_PATH + SWITCH)
    assert "authorization" not in relayed.headers
    assert relayed.headers[EPOCH_HEADER] == "2"
    assert SIGNATURE_HEADER in relayed.headers
    assert len(fake_engine.writes) == 1


async def test_a_refused_fenced_write_raises_the_stale_epoch(hosts, fenced_sidecar, fake_engine):
    await raise_fence(fenced_sidecar(), 4)

    async with writes(hosts(), 3) as client:
        with pytest.raises(StaleLeaseEpoch) as raised:
            await client.post(ENGINE + SWITCH, json={"new_role": "prefill"})

    assert (raised.value.epoch, raised.value.fence) == (3, 4)
    assert fake_engine.writes == []


async def test_a_sidecar_without_a_fence_lets_the_write_reach_the_engine_directly(
    hosts, fake_engine
):
    transport = hosts(fenced=False)
    unfenced: list[str] = []

    async with writes(transport, 3, unfenced) as client:
        written = await client.post(ENGINE + SWITCH, json={"new_role": "prefill"})

    assert written.status_code == 200
    assert [request.url.port for request in transport.sent] == [8010, 8000]
    assert fake_engine.writes[0].headers["authorization"] == f"Bearer {KEY}"
    assert unfenced == [SIDECAR]


async def test_announce_raises_the_fence_and_reports_a_stale_epoch(hosts):
    async with httpx.AsyncClient(transport=hosts()) as client:
        assert await announce(client, SIDECAR, KEY, 6) == 6
        with pytest.raises(StaleLeaseEpoch):
            await announce(client, SIDECAR, KEY, 5)

    async with httpx.AsyncClient(transport=hosts(fenced=False)) as client:
        assert await announce(client, SIDECAR, KEY, 6) is None


@pytest.mark.parametrize("content", ["{", '{"schema": "other"}'], ids=["malformed", "schema"])
def test_main_refuses_an_unreadable_fence_with_status_2(
    tmp_path, monkeypatch, capsys, fence_file, content
):
    fence_file.write_text(content)
    monkeypatch.setenv("NARWHAL_TEST_KEY", KEY)
    key = tmp_path / "attestation.key"
    key.write_text(ATTESTATION_KEY + "\n")
    argv = ["--document", str(tmp_path / "doc.json"), "--engine-base", ENGINE]
    argv += ["--key-file", str(key), "--attestation-url", "http://e0:8010/v1/attestation"]

    status = main([*argv, "--engine-key-env", "NARWHAL_TEST_KEY", "--fence-state", str(fence_file)])

    assert status == 2
    assert str(fence_file) in capsys.readouterr().err


async def test_a_newer_epoch_is_answered_only_after_an_admitted_write_reached_the_engine(
    document, identity, fence_file
):
    arrived, release = asyncio.Event(), asyncio.Event()
    order: list[str] = []

    async def engine(request: httpx.Request) -> httpx.Response:
        if request.url.path == SWITCH:
            arrived.set()
            await release.wait()
            order.append("write")
            return httpx.Response(200, json={"success": True})
        return httpx.Response(200, json={"version": VERSION})

    app = build_app(
        document,
        ENGINE,
        identity,
        transport=httpx.MockTransport(engine),
        reader=SglangIdentity(),
        process=lambda: STARTED,
        headers={"authorization": f"Bearer {KEY}"},
        signing_key=ATTESTATION_KEY.encode(),
        attestation_url="http://e0:8010/v1/attestation",
        fence=FenceGate(KEY, FenceMark(fence_file)),
        write_paths=(SWITCH,),
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=SIDECAR)

    async def announce() -> None:
        assert (await raise_fence(client, 6)).status_code == 200
        order.append("fence")

    earlier = asyncio.create_task(write(client, 5))
    await arrived.wait()
    newer = asyncio.create_task(announce())
    release.set()
    await asyncio.gather(earlier, newer)

    assert order == ["write", "fence"]


async def test_a_fenced_request_with_a_large_or_unsized_body_is_refused(fenced_sidecar):
    client = fenced_sidecar()
    body = b"x" * (64 * 1024 + 1)

    large = await client.post(
        FENCE_PATH, content=body, headers=signed_headers(KEY, FENCE_PATH, 3, body)
    )

    assert large.status_code == 413
    assert (await raise_fence(client, 3)).status_code == 200
