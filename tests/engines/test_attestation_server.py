"""Tests for the routes and the command line of the attestation sidecar."""

from __future__ import annotations

import json

import httpx
import msgpack
import pytest

from narwhal.backends.sglang.identity import SglangIdentity
from narwhal.backends.vllm.kv_events import VllmKvEvents
from narwhal.config import EngineContract
from narwhal.engines import attestation_server
from narwhal.engines.attestation import (
    ATTESTATION_PATH,
    AttestationDocument,
    EngineIdentity,
    signature_failures,
    verify_attestation,
)
from narwhal.engines.attestation_server import HcaPort, build_app, main, restore_residency
from narwhal.engines.kv_events import StoredBlocks
from narwhal.engines.residency import ResidencyIndex
from narwhal.engines.residency_feed import ResidencyFeed
from narwhal.engines.residency_state import ResidencyState

from ..conftest import ATTESTATION_KEY
from .conftest import STARTED, VERSION, routes, vllm_routes

pytestmark = pytest.mark.anyio
SIDECAR_URL = "http://e0:8010/v1/attestation"
NONCE = "0f" * 32


@pytest.fixture(scope="module", autouse=True)
def _warm_sidecar_app():
    build_app(
        AttestationDocument(EngineContract(), {}),
        "http://e0",
        EngineIdentity("1", 1.0),
        signing_key=ATTESTATION_KEY.encode(),
        attestation_url=SIDECAR_URL,
    )


@pytest.fixture
def sidecar(document, identity):
    """Factory of HTTP clients for a sidecar app bound to the test engine."""

    def make(engine: dict | None = None, **options) -> httpx.AsyncClient:
        app = build_app(
            document,
            "http://e0:8000",
            identity,
            signing_key=ATTESTATION_KEY.encode(),
            attestation_url=SIDECAR_URL,
            transport=routes(vllm_routes() if engine is None else engine),
            **options,
        )
        return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://sidecar")

    return make


async def test_the_sidecar_serves_health_and_a_verifiable_attestation(sidecar, contract, identity):
    client = sidecar()

    health = await client.get("/health")
    attestation = await client.get("/v1/attestation")

    assert health.json() == {"status": "ok"}
    assert verify_attestation(attestation.json(), contract, identity) == []


async def test_the_sidecar_signs_each_attestation_over_the_nonce_and_its_url(sidecar, fleet):
    payload = (await sidecar().get("/v1/attestation", params={"nonce": NONCE})).json()

    assert payload["schema_version"] == 2
    assert payload["signature"]["nonce"] == NONCE
    assert payload["signature"]["attestation_url"] == SIDECAR_URL
    assert signature_failures(fleet, fleet.engines[0], payload, NONCE) == []
    assert signature_failures(fleet, fleet.engines[0], payload, "1e" * 32) != []


async def test_a_pod_sidecar_with_the_engine_key_signs_with_the_attestation_key(sidecar, fleet):
    client = sidecar(headers={"Authorization": "Bearer k"}, evidence=dict)

    payload = (await client.get("/v1/attestation", params={"nonce": NONCE})).json()

    assert signature_failures(fleet, fleet.engines[0], payload, NONCE) == []


@pytest.mark.parametrize("nonce", ["short", "AB" * 32, "0f" * 65])
async def test_the_sidecar_refuses_a_malformed_nonce(sidecar, nonce):
    response = await sidecar().get("/v1/attestation", params={"nonce": nonce})

    assert response.status_code == 422


@pytest.mark.parametrize(
    ("engine", "detail"),
    [
        pytest.param(vllm_routes(started=STARTED + 1), "engine process changed", id="restarted"),
        pytest.param(vllm_routes(version="9.9"), "engine process changed", id="upgraded"),
        pytest.param({}, "engine identity unreadable", id="unreachable"),
    ],
)
@pytest.mark.parametrize("path", ["/health", "/v1/attestation", "/v1/hca", "/v1/residency"])
async def test_every_identity_checked_route_answers_503_for_another_engine(
    sidecar, engine, detail, path
):
    response = await sidecar(engine).get(path)

    assert response.status_code == 503
    assert detail in response.json()["detail"]


async def test_the_process_route_serves_the_clock_reading(sidecar):
    readings = [7.5]

    def clock() -> float:
        if not readings:
            raise ValueError("process ended")
        return readings.pop()

    client = sidecar(process=clock)

    assert (await client.get("/v1/process")).json() == {"process_start_time_seconds": 7.5}
    assert (await client.get("/v1/process")).status_code == 503
    assert (await sidecar().get("/v1/process")).status_code == 404


async def test_metrics_export_the_sidecar_and_kubelet_restart_counts(sidecar):
    client = sidecar(supervised=lambda: {"sidecar": 2}, kubelet=lambda: {"engine": 3})

    text = (await client.get("/metrics")).text

    assert 'narwhal_supervisor_restarts{process="sidecar"} 2.0' in text
    assert 'narwhal_kubelet_restarts{container="engine"} 3.0' in text


async def test_metrics_export_the_families_of_the_sidecar(sidecar, metric_series):
    client = sidecar(supervised=lambda: {"sidecar": 2}, kubelet=lambda: {"engine": 3})

    found, expected = metric_series("sidecar", (await client.get("/metrics")).text)

    assert found == expected
    assert all(family["series"] for family in found.values())


async def test_the_engine_metrics_route_relays_the_engine_metrics(sidecar):
    engine = vllm_routes() | {"/stats": "engine_metric 1\n"}

    relayed = await sidecar(engine, metrics_path="/stats").get("/v1/engine-metrics")
    failed = await sidecar(metrics_path="/stats").get("/v1/engine-metrics")

    assert relayed.text == "engine_metric 1\n"
    assert (failed.status_code, failed.json()["detail"]) == (
        503,
        "engine metrics returned HTTP 404",
    )


@pytest.mark.parametrize(
    ("sent", "status"), [(None, 401), ("Bearer wrong", 401), ("Bearer k", 200)]
)
async def test_pod_evidence_answers_only_a_request_with_the_engine_key(sidecar, sent, status):
    client = sidecar(headers={"Authorization": "Bearer k"}, evidence=lambda: {"files": {}})

    response = await client.get("/v1/pod-evidence", headers={"authorization": sent} if sent else {})

    assert response.status_code == status


async def test_unreadable_pod_evidence_answers_503(sidecar):
    def unreadable() -> dict:
        raise OSError("no record")

    response = await sidecar(evidence=unreadable).get("/v1/pod-evidence")

    assert (response.status_code, "no record" in response.json()["detail"]) == (503, True)


@pytest.fixture
def hca_host(tmp_path, monkeypatch):
    """HCA port directory of mlx5_0 port 1 with a boot ID."""
    monkeypatch.setattr(attestation_server, "INFINIBAND", tmp_path / "infiniband")
    monkeypatch.setattr(attestation_server, "BOOT_ID", tmp_path / "boot_id")
    (tmp_path / "boot_id").write_text("boot-1\n")
    port = tmp_path / "infiniband/mlx5_0/ports/1"
    port.mkdir(parents=True)
    return port


@pytest.mark.parametrize(
    ("counter", "reading"),
    [
        pytest.param("123\n", {"port_xmit_data": 123}, id="counted"),
        pytest.param("x", {"port_xmit_data": None}, id="garbled"),
        pytest.param(None, {"port_xmit_data": None, "counter_missing": True}, id="missing"),
    ],
)
async def test_the_hca_route_reads_the_port_counter(sidecar, hca_host, counter, reading):
    if counter is not None:
        (hca_host / "counters").mkdir()
        (hca_host / "counters/port_xmit_data").write_text(counter)
    hca = HcaPort("mlx5_0", 1, host="node-1")

    found = (await sidecar(hca=hca).get("/v1/hca")).json()

    assert found.items() >= ({"device": "mlx5_0", "port": 1, "boot_id": "boot-1"} | reading).items()
    assert found["host"] == "node-1"
    assert ("counter_error" in found) is (counter != "123\n")


async def test_the_hca_route_answers_404_without_a_port_and_503_without_a_boot_id(
    sidecar, hca_host, tmp_path
):
    (tmp_path / "boot_id").write_text("")

    assert (await sidecar().get("/v1/hca")).status_code == 404
    assert (await sidecar(hca=HcaPort("mlx5_0", 1)).get("/v1/hca")).status_code == 503


@pytest.mark.parametrize(
    ("value", "port"),
    [("mlx5_0:1", HcaPort("mlx5_0", 1)), ("ib.dev-2:12", HcaPort("ib.dev-2", 12))],
)
def test_hca_port_parses_device_and_port(value, port):
    assert HcaPort.parse(value) == port


@pytest.mark.parametrize("value", ["mlx5_0", "mlx5_0:0", "mlx5_0:1000", "a b:1"])
def test_hca_port_rejects_a_malformed_value(value):
    with pytest.raises(ValueError, match="DEVICE:PORT"):
        HcaPort.parse(value)


async def test_the_residency_routes_serve_the_snapshot_and_its_changes(sidecar):
    index = ResidencyIndex("m", "tokenizer")
    index.apply(0, [StoredBlocks((1,), None, (5, 6), 2)])
    client = sidecar(residency=index)

    snapshot = (await client.get("/v1/residency")).json()
    current = (await client.get("/v1/residency/events", params={"after": 0})).json()
    ahead = await client.get("/v1/residency/events", params={"after": 5})

    assert (snapshot["known"], snapshot["sequence"], snapshot["block_size"]) == (True, 0, 2)
    assert snapshot["process_start_time_seconds"] == STARTED
    assert current["epoch"] == snapshot["epoch"]
    assert current["changes"] == []
    assert ahead.status_code == 410


async def test_the_sidecar_answers_while_its_restored_index_catches_up(sidecar, replay):
    engine, endpoint = replay
    saved = ResidencyIndex("m", "tokenizer")
    saved.apply(0, [StoredBlocks((1,), None, (5, 6), 2)])
    index = ResidencyIndex("m", "tokenizer")
    index.restore(saved.state())
    client = sidecar(residency=index)
    feed = ResidencyFeed(index, "tcp://127.0.0.1:1", endpoint, decoder=VllmKvEvents())
    feed.start()
    try:
        assert engine.poll(900)
        peer, _, start = engine.recv_multipart()
        answers = [(await client.get(path)).status_code for path in ("/health", ATTESTATION_PATH)]
        replaying = (await client.get("/v1/residency")).json()
        stored = {
            "type": "BlockStored",
            "block_hashes": [2],
            "parent_block_hash": 1,
            "token_ids": [7, 8],
            "block_size": 2,
        }
        engine.send_multipart([peer, b"", start, msgpack.packb([1.0, [stored]])])
        engine.send_multipart([peer, b"", (-1).to_bytes(8, "big", signed=True), b""])
    finally:
        feed.stop()
    current = (await client.get("/v1/residency")).json()

    assert (int.from_bytes(start, "big"), answers) == (1, [200, 200])
    assert (replaying["known"], replaying["reason"]) == (False, "replaying buffered history")
    assert (current["known"], current["sequence"], current["reason"]) == (
        True,
        1,
        "restored at sequence 0",
    )
    assert len(current["groups"][0]["identities"]) == 2


@pytest.mark.parametrize(
    ("content", "message"),
    [
        pytest.param(None, "", id="missing"),
        pytest.param(b"\xc1", "narwhal-attest: ignored the residency index in", id="garbled"),
    ],
)
def test_a_sidecar_without_a_usable_saved_index_starts_unknown(tmp_path, capsys, content, message):
    path = tmp_path / "residency-state.msgpack"
    if content is not None:
        path.write_bytes(content)
    index = ResidencyIndex("m", "tokenizer")

    restore_residency(ResidencyState(path, EngineIdentity(VERSION, STARTED)), index)

    assert index.snapshot()["known"] is False
    assert capsys.readouterr().err.startswith(message)


async def test_the_residency_routes_answer_404_without_cache_events(sidecar):
    client = sidecar()

    assert (await client.get("/v1/residency")).status_code == 404
    assert (await client.get("/v1/residency/events", params={"after": 0})).status_code == 404


@pytest.mark.parametrize(("clock", "status"), [(STARTED, 200), (STARTED + 5, 503)])
async def test_a_guarded_engine_receives_the_key_only_from_its_bound_process(
    sidecar, clock, status
):
    keys: list[str | None] = []

    def server_info(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"version": VERSION})

    client = sidecar(
        {"/server_info": server_info},
        reader=SglangIdentity(),
        process=lambda: clock,
        headers={"authorization": "Bearer k"},
    )

    response = await client.get("/health")

    assert response.status_code == status
    assert keys == (["Bearer k"] if status == 200 else [])


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["--kv-events", "events"], id="kv-events-without-model"),
        pytest.param(["--residency-state", "state"], id="residency-state-without-kv-events"),
        pytest.param(["--pod", "name-only"], id="pod"),
        pytest.param(["--port", "70000"], id="port"),
        pytest.param(["--hca", "mlx5_0"], id="hca"),
        pytest.param(["--hca-host", "node-1"], id="hca-host-without-hca"),
        pytest.param(["--backend", "sglang"], id="no-process-clock"),
        pytest.param(["--engine-key-env", "NARWHAL_TEST_UNSET"], id="unset-key"),
        pytest.param(["--engine-pid", "1", "--engine-container", "c"], id="two-clocks"),
    ],
)
def test_main_rejects_invalid_arguments_with_status_2(tmp_path, monkeypatch, argv):
    monkeypatch.delenv("NARWHAL_TEST_UNSET", raising=False)

    with pytest.raises(SystemExit) as raised:
        main([*base_argv(tmp_path / "doc.json", tmp_path / "attestation.key"), *argv])

    assert raised.value.code == 2


def base_argv(document, key) -> list[str]:
    """Required arguments of the sidecar command."""
    return [
        *("--document", str(document), "--engine-base", "http://e0:8000"),
        *("--key-file", str(key), "--attestation-url", SIDECAR_URL),
    ]


@pytest.mark.parametrize(
    ("option", "value"),
    [("--key-file", None), ("--attestation-url", None), ("--attestation-url", "http://e0/other")],
    ids=["no-key-file", "no-attestation-url", "other-route"],
)
def test_main_requires_the_key_file_and_the_attestation_route(tmp_path, option, value):
    argv = base_argv(tmp_path / "doc.json", tmp_path / "attestation.key")
    index = argv.index(option)
    argv[index : index + 2] = [] if value is None else [option, value]

    with pytest.raises(SystemExit) as raised:
        main(argv)

    assert raised.value.code == 2


def test_main_fails_with_status_2_for_an_unreadable_document(tmp_path, attestation_key, capsys):
    path = tmp_path / "doc.json"

    status = main(base_argv(path, attestation_key))

    assert status == 2
    assert str(path) in capsys.readouterr().err


def written_document(document, tmp_path):
    """Path of the test attestation document, written as schema version 1."""
    path = tmp_path / "doc.json"
    raw = {"schema": "narwhal.attestation", "schema_version": 1}
    path.write_text(
        json.dumps(raw | {"contract": document.contract.fields(), "sources": document.sources})
    )
    return path


@pytest.mark.parametrize("key", ["", "ab" * 16], ids=["empty", "short"])
def test_main_fails_with_status_2_for_a_weak_attestation_key(document, tmp_path, capsys, key):
    weak = tmp_path / "weak.key"
    weak.write_text(key)

    status = main(base_argv(written_document(document, tmp_path), weak))

    assert status == 2
    assert str(weak) in capsys.readouterr().err


def test_main_restores_the_saved_index_before_it_starts_the_feed(
    document, identity, tmp_path, attestation_key, monkeypatch, capsys
):
    path = tmp_path / "residency-state.msgpack"
    saved = ResidencyIndex("m", document.contract.fingerprint())
    saved.apply(0, [StoredBlocks((1,), None, (5, 6), 2)])
    saved.apply(1, [StoredBlocks((2,), 1, (7, 8), 2)])
    ResidencyState(path, identity).save(saved)
    feeds: list[tuple[ResidencyIndex, ResidencyState]] = []

    class Feed:
        def __init__(self, index, *endpoints, state, **options) -> None:
            feeds.append((index, state))

        def start(self) -> None:
            """Start nothing."""

        def stop(self) -> None:
            """Stop nothing."""

    async def engine_identity(*args, **kwargs) -> EngineIdentity:
        return identity

    monkeypatch.setattr(attestation_server, "fetch_engine_identity", engine_identity)
    monkeypatch.setattr(attestation_server, "ResidencyFeed", Feed)
    monkeypatch.setattr(attestation_server.uvicorn, "run", lambda app, **options: None)
    argv = [
        *base_argv(written_document(document, tmp_path), attestation_key),
        *("--kv-events", str(tmp_path), "--model", "m", "--residency-state", str(path)),
    ]

    assert main(argv) == 0
    ((index, state),) = feeds
    assert (index.snapshot()["known"], index.reason) == (True, "restored at sequence 1")
    assert (state.path, state.saved) == (path, 1)
    assert "restored the residency index at sequence 1" in capsys.readouterr().err


def test_main_fails_with_status_1_when_the_engine_process_is_unreadable(
    document, tmp_path, attestation_key, capsys
):
    argv = [
        *base_argv(written_document(document, tmp_path), attestation_key),
        "--backend",
        "trtllm",
    ]

    status = main([*argv, "--engine-pid", "999999999"])

    assert status == 1
    assert "http://e0:8000" in capsys.readouterr().err
