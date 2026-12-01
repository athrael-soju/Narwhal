import asyncio
import contextlib
import copy
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx

from narwhal.backends import load as load_backend
from narwhal.backends.vllm.identity import parse_process_start
from narwhal.config import FleetConfig
from narwhal.contracts import ATTESTATION, versioned
from narwhal.engines import attestation
from narwhal.engines.attestation import (
    AttestationDocument,
    EngineIdentity,
    HcaPort,
    _payload_digest,
    build_app,
    fetch_engine_identity,
    launch_digest,
    make_attestation,
    read_hca_counters,
    verify_attestation,
)
from narwhal.engines.kv_events import StoredBlocks
from narwhal.engines.residency import ResidencyIndex
from tests.fixtures import ROOT, vllm_identity_engine


class AttestationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.contract = FleetConfig.load(ROOT / "tests/data/fleet.json").engine_contract
        self.document = AttestationDocument(
            self.contract, dict.fromkeys(self.contract.fields(), "test-launch")
        )
        self.identity = EngineIdentity(self.contract.engine_version, 100.0)

    def test_signed_document_matches_exact_live_identity(self):
        payload = make_attestation(self.document, self.identity)
        self.assertEqual(verify_attestation(payload, self.contract, self.identity), [])
        changed = replace(self.identity, process_start_time_seconds=101)
        self.assertTrue(
            any("process started" in p for p in verify_attestation(payload, self.contract, changed))
        )
        changed = replace(self.contract, head_size=2)
        self.assertTrue(
            any(
                "contract.head_size" in p
                for p in verify_attestation(payload, changed, self.identity)
            )
        )

    def test_launch_evidence_is_signed_and_verified(self):
        launched = replace(self.document, launch={"args": ["--max-num-seqs", "64"]})
        payload = make_attestation(launched, self.identity)
        self.assertEqual(
            payload["launch_digest"], launch_digest(self.contract.fields(), launched.launch)
        )
        self.assertEqual(verify_attestation(payload, self.contract, self.identity), [])
        restarted = make_attestation(
            launched, replace(self.identity, process_start_time_seconds=101)
        )
        self.assertEqual(restarted["launch_digest"], payload["launch_digest"])
        self.assertNotEqual(restarted["attestation_digest"], payload["attestation_digest"])
        tampered = copy.deepcopy(payload)
        tampered["launch"]["args"] = ["--max-num-seqs", "32"]
        tampered["attestation_digest"] = _payload_digest(tampered)
        self.assertIn(
            "launch_digest does not match the launch evidence",
            verify_attestation(tampered, self.contract, self.identity),
        )
        unpaired = {k: v for k, v in payload.items() if k != "launch_digest"}
        unpaired["attestation_digest"] = _payload_digest(unpaired)
        self.assertIn(
            "launch and launch_digest must appear together",
            verify_attestation(unpaired, self.contract, self.identity),
        )
        legacy = make_attestation(self.document, self.identity)
        self.assertNotIn("launch_digest", legacy)
        self.assertEqual(verify_attestation(legacy, self.contract, self.identity), [])

    def test_response_requires_the_engine_version_field(self):
        payload = make_attestation(self.document, self.identity)
        payload["engine"]["vllm_version"] = payload["engine"].pop("version")
        payload["attestation_digest"] = _payload_digest(payload)
        self.assertIn(
            f"engine version is None, the live engine reports {self.identity.version!r}",
            verify_attestation(payload, self.contract, self.identity),
        )

    def test_tampering_and_response_shapes_report_failures(self):
        payload = make_attestation(self.document, self.identity)
        for candidate, message in (
            (None, "not an object"),
            ({}, "missing response"),
            ({**payload, "extra": 1}, "unknown response"),
            ({**payload, "attestation_digest": "bad"}, "attestation_digest"),
            ({**payload, "sources": {}}, "sources missing"),
            ({**payload, "engine": []}, "engine identity"),
            (
                {
                    **payload,
                    "engine": {"version": "other", "process_start_time_seconds": True},
                },
                "not a number",
            ),
        ):
            with self.subTest(message=message):
                self.assertTrue(
                    any(
                        message in p
                        for p in verify_attestation(candidate, self.contract, self.identity)
                    )
                )

    def test_process_start_parser_handles_labels_and_invalid_values(self):
        self.assertEqual(parse_process_start('process_start_time_seconds{job="e"} 1.25e2\n'), 125)
        for value in (
            "",
            "process_start_time_seconds 0",
            "process_start_time_seconds -1",
            "process_start_time_seconds 1e999",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_process_start(value)

    def test_document_loader_validates_sources_and_exact_contract_types(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "attestation.json"
            body = versioned(
                ATTESTATION, {"contract": self.contract.fields(), "sources": self.document.sources}
            )
            path.write_text(json.dumps(body))
            self.assertEqual(AttestationDocument.load(path), self.document)
            for section, field, value in (
                ("sources", "head_size", ""),
                ("sources", "unknown", "source"),
                ("contract", "head_size", True),
                ("contract", "cross_layers_blocks", 1),
                ("contract", "engine_version", 1),
                ("contract", "enforce_handshake_compat", False),
                ("contract", "image_digest", "latest"),
            ):
                raw = copy.deepcopy(body)
                raw[section][field] = value
                path.write_text(json.dumps(raw))
                with self.subTest(section=section, field=field), self.assertRaises(ValueError):
                    AttestationDocument.load(path)

    def test_document_loader_rejects_unknown_contract_names(self):
        contract = self.contract.fields()
        contract["vllm_version"] = contract.pop("engine_version")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "attestation.json"
            path.write_text(
                json.dumps(
                    versioned(ATTESTATION, {"contract": contract, "sources": self.document.sources})
                )
            )
            with self.assertRaisesRegex(ValueError, "unknown .*contract field.*vllm_version"):
                AttestationDocument.load(path)

    def test_shipped_attestation_example_is_complete(self):
        document = AttestationDocument.load(ROOT / "config/engine-attestation.example.json")

        self.assertEqual(document.contract.missing(), [])
        self.assertEqual(set(document.sources), set(document.contract.fields()))

    async def test_sidecar_refuses_changed_or_unreachable_process(self):
        start = 100
        failed = False

        def handle(request):
            if failed:
                return httpx.Response(503)
            return vllm_identity_engine(request, self.identity.version, start)

        transport = httpx.MockTransport(handle)
        self.assertEqual(
            await fetch_engine_identity("http://engine", transport=transport), self.identity
        )
        app = build_app(self.document, "http://engine", self.identity, transport=transport)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sidecar"
        ) as client:
            self.assertEqual((await client.get("/health")).status_code, 200)
            self.assertEqual((await client.get("/v1/attestation")).status_code, 200)
            start = 101
            self.assertEqual((await client.get("/v1/attestation")).status_code, 503)
            failed = True
            self.assertEqual((await client.get("/health")).status_code, 503)

    async def test_sidecar_serves_a_guarded_engines_metrics_read_with_its_key(self):
        start = 100.0
        seen = []

        def handle(request):
            keyed = request.headers.get("authorization") == "Bearer engine-key"
            seen.append((request.url.path, keyed))
            if not keyed:
                return httpx.Response(401)
            return httpx.Response(200, text="sglang:num_running_reqs 1\n")

        app = build_app(
            self.document,
            "http://engine",
            self.identity,
            transport=httpx.MockTransport(handle),
            reader=load_backend("sglang").identity,
            process=lambda: start,
            headers={"Authorization": "Bearer engine-key"},
            metrics_path="/metrics",
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sidecar"
        ) as client:
            response = await client.get(attestation.ENGINE_METRICS_PATH)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.text, "sglang:num_running_reqs 1\n")
            self.assertEqual(seen, [("/metrics", True)])
            # Another engine process gets neither the key nor the request.
            start = 101.0
            self.assertEqual((await client.get(attestation.ENGINE_METRICS_PATH)).status_code, 503)
            self.assertEqual(seen, [("/metrics", True)])

    async def test_sidecar_reads_an_open_engines_metrics_without_the_key(self):
        seen = []

        def handle(request):
            seen.append(request.headers.get("authorization"))
            return httpx.Response(200, text="vllm:num_requests_running 1\n")

        app = build_app(
            self.document,
            "http://engine",
            self.identity,
            transport=httpx.MockTransport(handle),
            headers={"Authorization": "Bearer engine-key"},
            metrics_path="/metrics",
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sidecar"
        ) as client:
            self.assertEqual((await client.get(attestation.ENGINE_METRICS_PATH)).status_code, 200)
        self.assertEqual(seen, [None])

    async def test_sidecar_metrics_report_its_unit_and_pod_restarts(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(503))
        app = build_app(
            self.document,
            "http://engine",
            self.identity,
            transport=transport,
            supervised=lambda: {"sidecar": 2},
            kubelet=lambda: {"engine": 1, "attestation": 0},
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sidecar"
        ) as client:
            response = await client.get("/metrics")
        # The counts answer even while the engine does not.
        self.assertEqual(response.status_code, 200)
        self.assertIn('narwhal_supervisor_restarts{process="sidecar"} 2', response.text)
        self.assertIn('narwhal_kubelet_restarts{container="engine"} 1', response.text)

    async def test_pod_evidence_refuses_a_wrong_or_malformed_key_and_serves_the_engines(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(503))
        app = build_app(
            self.document,
            "http://engine",
            self.identity,
            transport=transport,
            headers={"Authorization": "Bearer engine-key"},
            evidence=lambda: {"files": {}},
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sidecar"
        ) as client:
            statuses = [
                (
                    await client.get(attestation.EVIDENCE_PATH, headers={"Authorization": sent})
                ).status_code
                for sent in (b"Bearer other", "Bearer engine-k\u00e9y".encode("latin-1"))
            ]
            answer = await client.get(
                attestation.EVIDENCE_PATH, headers={"Authorization": "Bearer engine-key"}
            )
        self.assertEqual(statuses, [401, 401])
        self.assertEqual((answer.status_code, answer.json()), (200, {"files": {}}))

    async def test_sidecar_serves_residency_only_with_an_event_feed(self):
        start = 100

        def handle(request):
            return vllm_identity_engine(request, self.identity.version, start)

        transport = httpx.MockTransport(handle)
        index = ResidencyIndex("model", self.document.contract.fingerprint())
        index.mark_empty()
        index.apply(0, [])
        index.apply(1, [])
        apps = {
            "residency": build_app(
                self.document, "http://engine", self.identity, transport=transport, residency=index
            ),
            "cold": build_app(self.document, "http://engine", self.identity, transport=transport),
        }
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=apps["residency"]), base_url="http://sidecar"
            ) as client,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=apps["cold"]), base_url="http://sidecar"
            ) as cold,
        ):
            snapshot = (await client.get("/v1/residency")).json()
            self.assertEqual((snapshot["known"], snapshot["sequence"]), (True, 1))
            self.assertEqual(snapshot["process_start_time_seconds"], 100)
            events = (await client.get("/v1/residency/events", params={"after": 0})).json()
            self.assertEqual((events["epoch"], len(events["changes"])), (snapshot["epoch"], 1))
            index.lose("sequence gap after 1")
            self.assertEqual(
                (await client.get("/v1/residency/events", params={"after": 1})).status_code, 410
            )
            self.assertEqual((await cold.get("/v1/residency")).status_code, 404)
            start = 101
            self.assertEqual((await client.get("/v1/residency")).status_code, 503)

    async def test_an_hca_reading_names_the_host_it_was_given(self):
        with tempfile.TemporaryDirectory() as folder:
            boot = Path(folder) / "boot_id"
            boot.write_text("boot-a\n")
            with (
                patch.object(attestation, "INFINIBAND", Path(folder)),
                patch.object(attestation, "BOOT_ID", boot),
            ):
                reading = HcaPort("mlx5_0", 1, host="node-a").counters()
                self.assertNotIn("host", HcaPort("mlx5_0", 1).counters())
        self.assertEqual((reading["host"], reading["boot_id"]), ("node-a", "boot-a"))
        for host, valid in (("node-a", True), ("", False), (7, False)):
            payload = {**reading, "host": host}
            transport = httpx.MockTransport(lambda request, p=payload: httpx.Response(200, json=p))
            with self.subTest(host=host):
                if valid:
                    found = await read_hca_counters(
                        "http://sidecar/v1/attestation", transport=transport
                    )
                    self.assertEqual(found["host"], "node-a")
                else:
                    with self.assertRaisesRegex(ValueError, "returned no HCA counters"):
                        await read_hca_counters(
                            "http://sidecar/v1/attestation", transport=transport
                        )

    async def test_hca_reading_refuses_a_counter_missing_that_is_not_true(self):
        payload = {
            "device": "mlx5_0",
            "port": 1,
            "boot_id": "boot-a",
            "port_xmit_data": None,
            "counter_error": "gone",
            "counter_missing": "yes",
        }
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
        with self.assertRaisesRegex(ValueError, "returned no HCA counters"):
            await read_hca_counters("http://sidecar/v1/attestation", transport=transport)

    async def test_hca_reading_without_a_counter_field_is_refused(self):
        payload = {"device": "mlx5_0", "port": 1, "boot_id": "boot-a", "counter_error": "gone"}
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
        with self.assertRaisesRegex(ValueError, "returned no HCA counters"):
            await read_hca_counters("http://sidecar/v1/attestation", transport=transport)

    async def test_sidecar_serves_hca_counters_only_for_its_hca_port(self):
        start = 100

        def handle(request):
            return vllm_identity_engine(request, self.identity.version, start)

        transport = httpx.MockTransport(handle)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            counters = root / "mlx5_0/ports/1/counters"
            counters.mkdir(parents=True)
            (counters / "port_xmit_data").write_text("4096\n")
            boot = root / "boot_id"
            boot.write_text("boot-a\n")
            hca = HcaPort.parse("mlx5_0:1")
            apps = {
                "hca": build_app(
                    self.document, "http://engine", self.identity, transport=transport, hca=hca
                ),
                "none": build_app(
                    self.document, "http://engine", self.identity, transport=transport
                ),
            }
            with (
                patch.object(attestation, "INFINIBAND", root),
                patch.object(attestation, "BOOT_ID", boot),
            ):
                async with (
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=apps["hca"]), base_url="http://sidecar"
                    ) as client,
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=apps["none"]), base_url="http://sidecar"
                    ) as none,
                ):
                    self.assertEqual(
                        (await client.get("/v1/hca")).json(),
                        {
                            "device": "mlx5_0",
                            "port": 1,
                            "boot_id": "boot-a",
                            "port_xmit_data": 4096,
                        },
                    )
                    self.assertEqual(
                        await read_hca_counters(
                            "http://sidecar/v1/attestation",
                            transport=httpx.ASGITransport(app=apps["hca"]),
                        ),
                        {
                            "device": "mlx5_0",
                            "port": 1,
                            "boot_id": "boot-a",
                            "port_xmit_data": 4096,
                        },
                    )
                    self.assertEqual((await none.get("/v1/hca")).status_code, 404)
                    self.assertIsNone(
                        await read_hca_counters(
                            "http://sidecar/v1/attestation",
                            transport=httpx.ASGITransport(app=apps["none"]),
                        )
                    )
                    # Without the counter, as for a device another network namespace sees,
                    # the port and host still publish, with the reason.
                    (counters / "port_xmit_data").unlink()
                    unreadable = await client.get("/v1/hca")
                    self.assertEqual(unreadable.status_code, 200)
                    reading = await read_hca_counters(
                        "http://sidecar/v1/attestation",
                        transport=httpx.ASGITransport(app=apps["hca"]),
                    )
                    assert reading is not None
                    self.assertEqual(
                        {k: reading[k] for k in ("device", "port", "boot_id", "port_xmit_data")},
                        {
                            "device": "mlx5_0",
                            "port": 1,
                            "boot_id": "boot-a",
                            "port_xmit_data": None,
                        },
                    )
                    self.assertIn("counters/port_xmit_data", reading["counter_error"])
                    self.assertNotIn("initial one", reading["counter_error"])
                    self.assertIs(reading["counter_missing"], True)
                    # A counter that holds no number is unreadable, not missing.
                    (counters / "port_xmit_data").write_text("none\n")
                    garbled = await read_hca_counters(
                        "http://sidecar/v1/attestation",
                        transport=httpx.ASGITransport(app=apps["hca"]),
                    )
                    assert garbled is not None
                    self.assertNotIn("counter_missing", garbled)
                    (counters / "port_xmit_data").unlink()
                    # A kernel shows a port without its counters to a network namespace other than
                    # the initial one, such as a node that runs as a container. No mount can show
                    # the counter, so the reason names the namespace.
                    counters.rmdir()
                    hidden = await read_hca_counters(
                        "http://sidecar/v1/attestation",
                        transport=httpx.ASGITransport(app=apps["hca"]),
                    )
                    assert hidden is not None
                    self.assertIsNone(hidden["port_xmit_data"])
                    self.assertIs(hidden["counter_missing"], True)
                    self.assertIn(
                        "shows port 1 of mlx5_0 here without its counters, as it does to every "
                        "network namespace but its initial one",
                        hidden["counter_error"],
                    )
                    boot.write_text("")
                    blank = await client.get("/v1/hca")
                    self.assertEqual(blank.status_code, 503)
                    self.assertIn("HCA port unreadable", blank.json()["detail"])
                    with self.assertRaisesRegex(ValueError, "HTTP 503: HCA port unreadable"):
                        await read_hca_counters(
                            "http://sidecar/v1/attestation",
                            transport=httpx.ASGITransport(app=apps["hca"]),
                        )
                    boot.write_text("boot-a\n")
                    counters.mkdir()
                    (counters / "port_xmit_data").write_text("4096\n")
                    start = 101
                    self.assertEqual((await client.get("/v1/hca")).status_code, 503)
        for value in ("mlx5_0", "mlx5_0:0", "mlx5_0:1,mlx5_1:1", "mlx 5:1"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "DEVICE:PORT"):
                HcaPort.parse(value)

    async def test_residency_events_report_the_state_of_their_changes(self):

        def handle(request):
            return vllm_identity_engine(request, self.identity.version, 100)

        index = ResidencyIndex("model", self.document.contract.fingerprint())
        index.apply(0, [])
        index.apply(1, [StoredBlocks((1,), None, (0, 1, 2, 3), 4)])
        read = index.changes_after

        def changes_after(after):
            result = read(after)
            index.lose("cache-event subscription failed")
            return result

        index.changes_after = changes_after
        app = build_app(
            self.document,
            "http://engine",
            self.identity,
            transport=httpx.MockTransport(handle),
            residency=index,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sidecar"
        ) as client:
            events = (await client.get("/v1/residency/events", params={"after": 0})).json()
        self.assertEqual(
            (events["sequence"], events["block_size"], events["reason"], len(events["changes"])),
            (1, 4, "complete event history", 1),
        )


# The route and field each backend whose identity needs the key publishes its version in.
KEYED_IDENTITY = {"sglang": ("/server_info", "version"), "llamacpp": ("/props", "build_info")}


class KeyedEngineSidecarTests(unittest.TestCase):
    """An engine that serves its identity only with its key still gets attested."""

    def setUp(self):
        contract = FleetConfig.load(ROOT / "tests/data/fleet.json").engine_contract
        self.document = AttestationDocument(contract, dict.fromkeys(contract.fields(), "launch"))
        self.version = contract.engine_version

    def engine(self, backend, seen):
        path, field = KEYED_IDENTITY[backend]

        def handle(request):
            seen.append(request.headers.get("authorization"))
            if request.headers.get("authorization") != "Bearer engine-key":
                return httpx.Response(401, json={"error": "Unauthorized"})
            if request.url.path != path:
                return httpx.Response(404)
            return httpx.Response(200, json={field: self.version})

        return httpx.MockTransport(handle)

    def run_sidecar(self, backend, argv, clock=lambda: 100.0, **kwargs):
        """Run `main` against the fake engine, whose process start `clock` reads.

        Return its status, stderr, the headers the engine saw, and the served app's /health status.
        """
        seen: list[str | None] = []
        transport = self.engine(backend, seen)
        client = httpx.AsyncClient
        served = {}
        with (
            patch.object(attestation.AttestationDocument, "load", return_value=self.document),
            patch.object(attestation, "process_clock", return_value=clock),
            patch.object(
                attestation.httpx,
                "AsyncClient",
                lambda **options: client(**{**options, "transport": transport}),
            ),
            patch.object(attestation.uvicorn, "run", lambda app, **_: served.update(app=app)),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            status = attestation.main(
                [
                    "--document",
                    "document.json",
                    "--engine-base",
                    "http://engine",
                    "--backend",
                    backend,
                    "--engine-pid",
                    "1",
                    *argv,
                ],
                **kwargs,
            )
            health = None
            if "app" in served:

                async def probe():
                    async with client(
                        transport=httpx.ASGITransport(app=served["app"]),
                        base_url="http://sidecar",
                    ) as sidecar:
                        return (await sidecar.get("/health")).status_code

                health = asyncio.run(probe())
        return status, stderr.getvalue(), seen, health

    def test_sidecar_sends_the_engine_key_it_is_given_on_every_engine_request(self):
        for backend in KEYED_IDENTITY:
            with self.subTest(backend=backend):
                status, _, seen, health = self.run_sidecar(
                    backend, [], engine_headers={"Authorization": "Bearer engine-key"}
                )
                self.assertEqual((status, health), (0, 200))
                # Startup and /health each read the identity with the key.
                self.assertEqual(seen, ["Bearer engine-key"] * 2)

    def test_sidecar_reads_the_engine_key_from_the_variable_it_names(self):
        for backend in KEYED_IDENTITY:
            with (
                self.subTest(backend=backend),
                patch.dict(os.environ, {"ENGINE_KEY": "engine-key"}),
            ):
                status, _, seen, health = self.run_sidecar(
                    backend, ["--engine-key-env", "ENGINE_KEY"]
                )
                self.assertEqual((status, health), (0, 200))
                self.assertEqual(seen, ["Bearer engine-key"] * 2)

    def test_an_unset_key_variable_is_an_argument_error(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as exit:
            self.run_sidecar("sglang", ["--engine-key-env", "ENGINE_KEY"])
        self.assertEqual(exit.exception.code, 2)

    def test_sidecar_sends_no_key_to_an_engine_process_that_replaced_the_bound_one(self):
        for backend in KEYED_IDENTITY:
            starts = iter([100.0, 200.0])
            with self.subTest(backend=backend):
                status, _, seen, health = self.run_sidecar(
                    backend,
                    [],
                    clock=lambda starts=starts: next(starts),
                    engine_headers={"Authorization": "Bearer engine-key"},
                )
                self.assertEqual((status, health), (0, 503))
                # Only the startup read reached the engine.
                self.assertEqual(seen, ["Bearer engine-key"])

    def test_a_refused_key_fails_startup_without_logging_the_key(self):
        status, stderr, seen, health = self.run_sidecar(
            "sglang", [], engine_headers={"Authorization": "Bearer wrong-key"}
        )
        self.assertEqual((status, health), (1, None))
        self.assertIn("401 Unauthorized", stderr)
        self.assertNotIn("wrong-key", stderr)
        self.assertEqual(seen, ["Bearer wrong-key"])
