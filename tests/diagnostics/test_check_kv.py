"""Preflight KV transfer, HCA and directed KV evidence gates."""

import asyncio
import io
import json
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from hashlib import sha256
from unittest.mock import AsyncMock, patch

import httpx

from narwhal.backends import load as load_backend
from narwhal.backends.vllm import NixlConnector
from narwhal.diagnostics.check import evidence, preflight, profiles, transfer
from narwhal.diagnostics.check.report import Report
from narwhal.diagnostics.check.transfer import gate_consume, gate_produce
from narwhal.engines.client import EngineClient, EngineError
from narwhal.engines.stream import parse_event
from narwhal.engines.validation import validation_pairs
from narwhal.profiling.generation import GenerationEvidence
from narwhal.profiling.store import ProfileStore
from tests.diagnostics.preflight_case import PreflightCase
from tests.fixtures import HandoffClient, profile
from tests.wire import engine_transports, vllm_engine


class PreflightTests(PreflightCase):
    async def test_a_decode_reply_can_report_its_own_kv_transfer(self):
        connector = NixlConnector()
        result = connector.prefill_result(
            {"kv_transfer_params": {"remote_engine_id": "e", "remote_block_ids": [0]}},
            url=self.cfg.engines[0].url,
            endpoint="/v1/completions",
            request_id="request",
        )
        calls = []

        def output(seconds):
            async def decode(*args, **kwargs):
                calls.append((args[3], kwargs.get("trailer")))
                yield [parse_event('data: {"choices":[{"text":"x","token_ids":[1]}]}')]
                yield [parse_event("data: [DONE]"), parse_event(f'data: {{"kv_s": {seconds}}}')]

            return decode

        dialect = type(load_backend(self.cfg.backend).dialect)

        def reported(self, payloads):
            return next((p["kv_s"] for p in payloads if "kv_s" in p), None)

        pair = [(self.cfg.engines[0].iid, self.cfg.engines[1].iid)]
        src, dst = pair[0]
        snapshot = {
            "iid": src,
            "engine_version": "0.29.0",
            "process_start_time_seconds": 1.0,
            "attestation_digest": "sha256:a",
            "transfer_count": None,
            "transfer_seconds_sum": None,
        }
        outcomes = []
        for seconds in (0.25, "null"):
            client = HandoffClient(prefill=AsyncMock(return_value=result), decode=output(seconds))
            with (
                patch.object(dialect, "transfer_report_headers", {"x-report": "1"}),
                patch.object(dialect, "leg_transfer_seconds", reported),
                patch.object(transfer, "validation_pairs", return_value=pair),
                patch.object(transfer, "pair_snapshot", new=AsyncMock(return_value=snapshot)),
            ):
                report = Report()
                await gate_consume(
                    self.cfg,
                    {src, dst},
                    {src: result, dst: result},
                    client,
                    report,
                    True,
                    evidence=report.pairs,
                )
            outcomes.append(report)
        self.assertEqual(outcomes[0].failed, [])
        self.assertEqual(
            (
                outcomes[0].pairs[0]["transfer_count_delta"],
                outcomes[0].pairs[0]["transfer_seconds"],
            ),
            (1.0, 0.25),
        )
        self.assertIn("produced no observed consumer KV transfer", outcomes[1].failed[0])
        self.assertEqual(calls[0], ({"x-report": "1"}, True))

    async def test_produce_failure_and_consume_empty_output_are_failures(self):
        connector = NixlConnector()
        result = connector.prefill_result(
            {"kv_transfer_params": {"remote_engine_id": "e0", "remote_block_ids": [0]}},
            url=self.cfg.engines[0].url,
            endpoint="/v1/completions",
            request_id="p",
        )
        client = HandoffClient(
            prefill=AsyncMock(
                side_effect=[result, EngineError("prefill", "http://e", 500, "failed")]
            )
        )
        report = Report()
        produced = await gate_produce(self.cfg, {"e0", "e3"}, client, report)
        self.assertEqual(set(produced), {"e0"})
        self.assertTrue(client.prefill.await_args_list[0].args[2]["ignore_eos"])
        self.assertEqual(len(report.failed), 1)

        async def empty(*args, **kwargs):
            yield [parse_event('data: {"choices":[]}')]

        client.prefill = AsyncMock(return_value=result)
        client.decode = empty
        report = Report()
        await gate_consume(
            self.cfg, {"e0", "e3"}, {"e0": result, "e3": result}, client, report, mesh=False
        )
        self.assertEqual(len(report.failed), 2)

    async def test_consume_attempts_salt_both_legs_with_a_fresh_value(self):
        connector = NixlConnector()
        result = connector.prefill_result(
            {"kv_transfer_params": {"remote_engine_id": "e0", "remote_block_ids": [0]}},
            url=self.cfg.engines[0].url,
            endpoint="/v1/completions",
            request_id="p",
        )
        decoded = []

        async def output(url, endpoint, body, headers, params, **kwargs):
            decoded.append(body)
            yield [parse_event('data: {"choices":[{"text":"x","token_ids":[1]}]}')]

        client = HandoffClient(prefill=AsyncMock(return_value=result), decode=output)
        pair = [(self.cfg.engines[0].iid, self.cfg.engines[1].iid)]
        with patch.object(transfer, "validation_pairs", return_value=pair):
            report = Report()
            await gate_consume(
                self.cfg, set(pair[0]), dict.fromkeys(pair[0], result), client, report, True, 3
            )
        self.assertEqual(report.failed, [])
        produced = [call.args[2] for call in client.prefill.await_args_list]
        self.assertEqual(len(produced), 3)
        self.assertEqual(
            [body["cache_salt"] for body in decoded], [body["cache_salt"] for body in produced]
        )
        self.assertEqual(len({body["cache_salt"] for body in produced}), 3)
        self.assertTrue(all(body["min_tokens"] == 4 and body["ignore_eos"] for body in decoded))

    async def test_hca_gate_reads_each_sidecar_that_publishes_its_hca(self):
        status = {"engine-0.invalid": 200, "engine-3.invalid": 404}

        def sidecar(request):
            self.assertEqual(request.url.path, "/v1/hca")
            code = status[request.url.host]
            if code != 200:
                return httpx.Response(code, json={"detail": "HCA port unreadable: gone"})
            reading = {"device": "mlx5_0", "port": 1, "boot_id": "a", "port_xmit_data": 7}
            return httpx.Response(200, json=reading)

        report = Report()
        ports = await transfer.gate_hca(
            self.cfg, {"e0", "e3"}, report, httpx.MockTransport(sidecar)
        )
        self.assertEqual(set(ports), {"e0"})
        self.assertEqual(report.failed, [])
        status["engine-3.invalid"] = 503
        report = Report()
        ports = await transfer.gate_hca(
            self.cfg, {"e0", "e3"}, report, httpx.MockTransport(sidecar)
        )
        self.assertEqual(set(ports), {"e0"})
        self.assertEqual(len(report.failed), 1)
        self.assertRegex(report.failed[0], r"^e3 HCA counters: .* HTTP 503: HCA port unreadable")

    async def test_hca_gate_needs_the_counters_only_for_an_engine_with_a_same_host_peer(self):
        missing = "/sys/class/infiniband/mlx5_0/ports/1/counters/port_xmit_data: missing"
        boots = {"engine-0.invalid": "a", "engine-3.invalid": "b"}

        def sidecar(request):
            host = request.url.host
            reading = {"device": "mlx5_0", "port": 1, "boot_id": boots[host]}
            if host == "engine-0.invalid":
                reading.update(port_xmit_data=None, counter_error=missing)
            else:
                reading["port_xmit_data"] = 7
            return httpx.Response(200, json=reading)

        transport = httpx.MockTransport(sidecar)
        report = Report()
        with redirect_stdout(io.StringIO()) as printed:
            ports = await transfer.gate_hca(self.cfg, {"e0", "e3"}, report, transport)
        self.assertEqual((set(ports), report.failed), ({"e3"}, []))
        self.assertIn(
            "e0 sends KV through HCA mlx5_0:1 and has no same-host peer; the same-host HCA "
            "check does not apply",
            printed.getvalue(),
        )
        boots["engine-3.invalid"] = "a"
        report = Report()
        with redirect_stdout(io.StringIO()):
            ports = await transfer.gate_hca(self.cfg, {"e0", "e3"}, report, transport)
        self.assertEqual(set(ports), {"e3"})
        self.assertEqual(
            report.failed,
            [
                "e0 HCA mlx5_0:1 counters are unreadable, and its same-host KV with e3 needs "
                f"them: {missing}"
            ],
        )

    async def test_hca_gate_tells_hosts_apart_by_the_node_each_reading_names(self):
        # Kubernetes nodes that run in containers share their kernel, and with it a boot ID.
        missing = "/sys/class/infiniband/mlx5_0/ports/1/counters/port_xmit_data: missing"
        hosts = {"engine-0.invalid": "node-a", "engine-3.invalid": "node-b"}

        def sidecar(request):
            reading = {"device": "mlx5_0", "port": 1, "boot_id": "shared", "port_xmit_data": None}
            reading["counter_error"] = missing
            if hosts[request.url.host] is not None:
                reading["host"] = hosts[request.url.host]
            return httpx.Response(200, json=reading)

        transport = httpx.MockTransport(sidecar)
        report = Report()
        with redirect_stdout(io.StringIO()):
            await transfer.gate_hca(self.cfg, {"e0", "e3"}, report, transport)
        self.assertEqual(report.failed, [])
        for named in ("node-a", None):
            hosts["engine-3.invalid"] = named
            hosts["engine-0.invalid"] = named
            report = Report()
            with redirect_stdout(io.StringIO()):
                await transfer.gate_hca(self.cfg, {"e0", "e3"}, report, transport)
            self.assertEqual(len(report.failed), 2, named)

    async def test_a_one_node_ucx_tcp_fleet_passes_the_hca_gate_with_no_hca_readings(self):
        # ucx_tcp sidecars publish no HCA port; a containerised node may not expose HCA counters.
        def sidecar(request):
            self.assertEqual(request.url.path, "/v1/hca")
            return httpx.Response(404, json={"detail": "Not Found"})

        report = Report()
        with redirect_stdout(io.StringIO()) as printed:
            ports = await transfer.gate_hca(
                self.cfg, {"e0", "e3"}, report, httpx.MockTransport(sidecar)
            )
        self.assertEqual((ports, report.failed), ({}, []))
        self.assertEqual(printed.getvalue(), "")

    async def test_a_mixed_layout_still_needs_the_counters_of_its_same_node_pair(self):
        # still needs readable counters, and the engine on node-b needs none.
        missing = "/sys/class/infiniband/mlx5_0/ports/1/counters/port_xmit_data: missing"
        third = replace(
            self.cfg.engines[-1],
            iid="e4",
            url="http://engine-4.invalid:8000",
            attestation_url="http://engine-4.invalid:8001/v1/attestation",
        )
        self.cfg.engines.append(third)
        hosts = {"engine-0.invalid": "node-a", "engine-3.invalid": "node-a"}

        def sidecar(request):
            host = request.url.host
            reading = {"device": "mlx5_0", "port": 1, "boot_id": "shared"}
            if host in hosts:
                reading.update(host=hosts[host], port_xmit_data=None, counter_error=missing)
            else:
                reading.update(host="node-b", port_xmit_data=7)
            return httpx.Response(200, json=reading)

        report = Report()
        with redirect_stdout(io.StringIO()):
            ports = await transfer.gate_hca(
                self.cfg, {"e0", "e3", "e4"}, report, httpx.MockTransport(sidecar)
            )
        self.assertEqual(set(ports), {"e4"})
        self.assertEqual(len(report.failed), 2, report.failed)
        for iid, peer in (("e0", "e3"), ("e3", "e0")):
            self.assertIn(
                f"{iid} HCA mlx5_0:1 counters are unreadable, and its same-host KV with {peer} "
                f"needs them: {missing}",
                report.failed,
            )

    async def test_hca_gate_skips_the_same_host_check_of_a_port_without_counter_files(self):
        # A node in a network namespace of its own lists its HCA port without counter files.
        missing = "/sys/class/infiniband/mlx5_0/ports/1/counters/port_xmit_data: missing"
        hosts = {"engine-0.invalid": "node-a", "engine-3.invalid": "node-a"}

        def sidecar(request):
            reading = {"device": "mlx5_0", "port": 1, "boot_id": "shared"}
            reading["host"] = hosts[request.url.host]
            if request.url.host == "engine-0.invalid":
                reading.update(port_xmit_data=None, counter_error=missing, counter_missing=True)
            else:
                reading["port_xmit_data"] = 7
            return httpx.Response(200, json=reading)

        report = Report()
        with redirect_stdout(io.StringIO()) as printed:
            ports = await transfer.gate_hca(
                self.cfg, {"e0", "e3"}, report, httpx.MockTransport(sidecar)
            )
        self.assertEqual(set(ports), {"e3"})
        self.assertEqual((report.failed, report.skipped), ([], []))
        self.assertEqual(report.hca_unchecked, ["e0"])
        self.assertIn(
            "  SKIP  e0 on node-a: same-host HCA check skipped, because HCA mlx5_0:1 has no "
            "counter files. Its KV with e3 goes unchecked\n",
            printed.getvalue(),
        )
        # An engine with a counter on the same node is still checked.
        self.assertIn("  ok    e3 sends KV through HCA mlx5_0:1\n", printed.getvalue())

    async def test_directed_evidence_lists_the_engines_left_without_an_hca_check(self):
        fleet_path = self.cfg.profiles_path.parent / "fleet.json"
        fleet_path.write_text("{}")
        evidence_path = fleet_path.parent / "kv-evidence.json"
        report = Report(hca_unchecked=["e0"])
        digest = sha256(fleet_path.read_bytes()).hexdigest()
        evidence.write_directed_evidence(
            self.cfg, report, 1, evidence_path, fleet_path, digest, None
        )
        document = json.loads(evidence_path.read_text())
        self.assertEqual((document["status"], document["hca_unchecked"]), ("passed", ["e0"]))

    async def test_consume_requires_same_host_kv_to_cross_the_producer_hca(self):
        connector = NixlConnector()
        result = connector.prefill_result(
            {"kv_transfer_params": {"remote_engine_id": "e0", "remote_block_ids": [0]}},
            url=self.cfg.engines[0].url,
            endpoint="/v1/completions",
            request_id="p",
        )

        async def output(*args, **kwargs):
            yield [parse_event('data: {"choices":[{"text":"x","token_ids":[1]}]}')]

        def reading(boot, words=0):
            return {"device": "mlx5_0", "port": 1, "boot_id": boot, "port_xmit_data": words}

        src, dst = (spec.iid for spec in self.cfg.engines)
        same = {src: reading("a"), dst: reading("a")}

        async def consume(hca, readings, pairs=None):
            client = HandoffClient(prefill=AsyncMock(return_value=result), decode=output)
            report = Report()
            reader = AsyncMock(side_effect=readings)
            printed = io.StringIO()
            with ExitStack() as stack:
                stack.enter_context(patch.object(transfer, "read_hca_counters", new=reader))
                stack.enter_context(redirect_stdout(printed))
                if pairs is not None:
                    stack.enter_context(
                        patch.object(
                            transfer,
                            "validation_pairs",
                            side_effect=lambda specs, mesh=False: (
                                validation_pairs(specs, True) if mesh else pairs
                            ),
                        )
                    )
                await gate_consume(
                    self.cfg,
                    {src, dst},
                    {src: result, dst: result},
                    client,
                    report,
                    pairs is None,
                    hca=hca,
                )
            return report, reader, printed.getvalue()

        def counters(*words):
            return [reading("a", value) for value in words]

        report, reader, printed = await consume(same, counters(10, 30, 5, 9))
        self.assertEqual((report.failed, report.skipped), ([], []))
        self.assertEqual(reader.await_count, 4)
        self.assertIn(f"ok    {src} -> {dst} sent 80 bytes through {src}'s HCA", printed)
        self.assertIn(f"ok    {dst} -> {src} sent 16 bytes through {dst}'s HCA", printed)

        report, _, _ = await consume(same, counters(10, 10, 5, 9))
        self.assertEqual(
            report.failed,
            [
                f"{src} -> {dst}: same-host KV left no traffic on {src}'s HCA mlx5_0:1, so UCX "
                "moved it through shared memory or CUDA IPC"
            ],
        )

        report, reader, _ = await consume({src: reading("a"), dst: reading("b")}, [])
        self.assertEqual((report.failed, report.skipped), ([], []))
        reader.assert_not_awaited()

        report, _, _ = await consume(same, counters(10, 30), pairs=[(src, dst)])
        self.assertEqual(report.failed, [])
        self.assertEqual(
            report.skipped,
            [
                f"{dst} HCA path: no probe sent KV from {dst} to {src} on its host; "
                "run the full mesh to check it"
            ],
        )

        report, _, _ = await consume(same, [*counters(10), reading("b", 30), *counters(5, 9)])
        self.assertEqual(len(report.failed), 1)
        self.assertIn("no longer publishes HCA mlx5_0:1", report.failed[0])

    async def test_directed_kv_evidence_requires_a_live_transfer_and_stable_process(self):
        connector = NixlConnector()
        result = connector.prefill_result(
            {
                "kv_transfer_params": {
                    "remote_engine_id": "engine",
                    "remote_block_ids": [0],
                    "remote_host": "192.0.2.1",
                    "remote_port": 5701,
                    "transfer_mode": "pull",
                }
            },
            url=self.cfg.engines[0].url,
            endpoint="/v1/completions",
            request_id="request",
        )

        async def output(*args, **kwargs):
            yield [parse_event('data: {"choices":[{"text":"x","token_ids":[1]}]}')]

        client = HandoffClient(prefill=AsyncMock(return_value=result), decode=output)

        def snapshot(iid, *, start=100.0, transfers=0.0):
            return {
                "iid": iid,
                "engine_version": "0.29.0",
                "process_start_time_seconds": start,
                "attestation_digest": "sha256:attested",
                "transfer_count": transfers,
                "transfer_seconds_sum": transfers * 0.2,
            }

        pair = [(self.cfg.engines[0].iid, self.cfg.engines[1].iid)]
        src, dst = pair[0]
        with (
            patch.object(transfer, "validation_pairs", return_value=pair),
            patch.object(
                transfer,
                "pair_snapshot",
                new=AsyncMock(
                    side_effect=[
                        snapshot(src),
                        snapshot(dst),
                        snapshot(src),
                        snapshot(dst, transfers=1.0),
                    ]
                ),
            ),
        ):
            report = Report()
            await gate_consume(
                self.cfg,
                {src, dst},
                {src: result, dst: result},
                client,
                report,
                True,
                evidence=report.pairs,
            )
        self.assertEqual(report.failed, [])
        self.assertEqual(report.pairs[0]["status"], "passed")
        self.assertEqual(report.pairs[0]["transfer_seconds"], 0.2)
        self.assertEqual(report.pairs[0]["remote_port"], 5701)
        self.assertIsInstance(report.pairs[0]["first_token_seconds"], float)

        with (
            patch.object(transfer, "validation_pairs", return_value=pair),
            patch.object(
                transfer,
                "pair_snapshot",
                new=AsyncMock(
                    side_effect=[
                        snapshot(src),
                        snapshot(dst),
                        snapshot(src, start=101.0),
                        snapshot(dst, transfers=1.0),
                    ]
                ),
            ),
        ):
            report = Report()
            await gate_consume(
                self.cfg,
                {src, dst},
                {src: result, dst: result},
                client,
                report,
                True,
                evidence=report.pairs,
            )
        self.assertEqual(report.pairs[0]["status"], "failed")
        self.assertIn("process or attestation changed", report.failed[0])

    async def test_consume_bounds_stalled_stream_when_gap_timeout_is_disabled(self):
        self.cfg.request_timeout_s = 60
        self.cfg.decode_read_timeout_s = 0
        src, dst = self.cfg.engines[0].iid, self.cfg.engines[1].iid
        closed = asyncio.Event()
        deadlines: list[asyncio.Timeout] = []

        class RecordedDeadline:
            def __getattr__(self, name):
                return getattr(asyncio, name)

            def timeout(self, delay):
                deadlines.append(asyncio.timeout(delay))
                return deadlines[-1]

        class StalledStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"text":"x","token_ids":[1]}]}\n\n'
                await asyncio.Event().wait()

            async def aclose(self):
                closed.set()

        payload = {"kv_transfer_params": {"remote_engine_id": "engine", "remote_block_ids": [0]}}

        def answer(request):
            if json.loads(request.content).get("stream"):
                return httpx.Response(200, stream=StalledStream())
            return httpx.Response(200, json=payload)

        client = EngineClient(
            **vllm_engine(),
            read_timeout_s=self.cfg.decode_read_timeout_s,
            **engine_transports(answer),
        )
        decode_handoff = client.decode_handoff

        async def expire_after_first_batch(*args, **kwargs):
            async for batch in decode_handoff(*args, **kwargs):
                yield batch
                # The stream stalls after this token, so the request deadline expires mid-stream.
                deadlines[0].reschedule(asyncio.get_running_loop().time())

        result = NixlConnector().prefill_result(
            payload,
            url=self.cfg.engines[0].url,
            endpoint="/v1/completions",
            request_id="request",
        )
        try:
            with (
                patch.object(transfer, "validation_pairs", return_value=[(src, dst)]),
                patch.object(
                    transfer, "pair_snapshot", new=AsyncMock(return_value={"iid": src})
                ) as snapshot,
                patch.object(transfer, "asyncio", RecordedDeadline()),
                patch.object(client, "decode_handoff", expire_after_first_batch),
            ):
                report = Report()
                await asyncio.wait_for(
                    gate_consume(
                        self.cfg,
                        {src, dst},
                        {src: result, dst: result},
                        client,
                        report,
                        True,
                        evidence=report.pairs,
                    ),
                    timeout=5,
                )
        finally:
            await client.aclose()
        self.assertEqual(snapshot.await_count, 2)
        await asyncio.wait_for(closed.wait(), 5)
        self.assertEqual(report.pairs[0]["status"], "failed")
        self.assertEqual(report.pairs[0]["failure_kind"], "request_deadline_exceeded")
        self.assertIsInstance(report.pairs[0]["first_token_seconds"], float)
        self.assertIn("request deadline", report.failed[0])

    async def test_directed_kv_evidence_reports_side_channel_and_layout_failures(self):
        connector = NixlConnector()
        result = connector.prefill_result(
            {"kv_transfer_params": {"remote_engine_id": "engine", "remote_block_ids": [0]}},
            url=self.cfg.engines[0].url,
            endpoint="/v1/completions",
            request_id="request",
        )
        src, dst = self.cfg.engines[0].iid, self.cfg.engines[1].iid
        for detail in ("NIXL side channel connection refused", "incompatible cache layout"):

            async def failed(*args, failure_detail=detail, **kwargs):
                raise EngineError("decode", self.cfg.engines[1].url, 503, failure_detail)
                yield []

            client = HandoffClient(prefill=AsyncMock(return_value=result), decode=failed)
            with (
                patch.object(transfer, "validation_pairs", return_value=[(src, dst)]),
                patch.object(transfer, "pair_snapshot", new=AsyncMock(return_value={"iid": src})),
            ):
                report = Report()
                await gate_consume(
                    self.cfg,
                    {src, dst},
                    {src: result, dst: result},
                    client,
                    report,
                    True,
                    evidence=report.pairs,
                )
            self.assertEqual(report.pairs[0]["status"], "failed")
            self.assertIn(detail, report.failed[0])

    async def test_saved_directed_kv_evidence_expires_on_process_restart(self):
        fleet_path = self.cfg.profiles_path.parent / "fleet.json"
        fleet_path.write_text("{}")
        evidence_path = fleet_path.parent / "kv-evidence.json"

        def snapshot(iid, start=100.0):
            return {
                "iid": iid,
                "engine_version": "0.29.0",
                "process_start_time_seconds": start,
                "attestation_digest": "sha256:attested",
            }

        pairs = validation_pairs(self.cfg.engines, mesh=True)
        rows = [
            {
                "producer": src,
                "consumer": dst,
                "status": "passed",
                "producer_before": snapshot(src),
                "producer_after": snapshot(src),
                "consumer_before": snapshot(dst),
                "consumer_after": snapshot(dst),
                "output_tokens": 3,
                "transfer_count_delta": 1,
                "transfer_seconds": 0.2,
            }
            for src, dst in pairs
        ]
        evidence_path.write_text(
            json.dumps(
                {
                    "schema": "narwhal.directed-kv-evidence",
                    "schema_version": 1,
                    "status": "passed",
                    "failed": [],
                    "skipped": [],
                    "fleet_sha256": sha256(fleet_path.read_bytes()).hexdigest(),
                    "profile_sha256": sha256(self.cfg.profiles_path.read_bytes()).hexdigest(),
                    "contract_fingerprint": self.cfg.engine_contract.fingerprint(),
                    "expected_pairs": [list(pair) for pair in pairs],
                    "repeats": 1,
                    "pairs": rows,
                }
            )
        )
        with patch.object(
            evidence,
            "pair_snapshot",
            new=AsyncMock(side_effect=lambda cfg, iid, key=None: snapshot(iid)),
        ):
            self.assertEqual(
                await evidence.verify_directed_kv_evidence(self.cfg, fleet_path, evidence_path), []
            )
        with patch.object(
            evidence,
            "pair_snapshot",
            new=AsyncMock(side_effect=lambda cfg, iid, key=None: snapshot(iid, start=101.0)),
        ):
            failures = await evidence.verify_directed_kv_evidence(
                self.cfg, fleet_path, evidence_path
            )
        self.assertTrue(any("changed since KV qualification" in failure for failure in failures))

    async def test_directed_qualification_binds_the_full_mesh_and_profiles(self):
        digest = "sha256:" + "a" * 64
        for restart_at, repeats, changed_file in (
            (None, 1, None),
            (None, 2, None),
            (4, 1, None),
            (4, 2, None),
            (0, 1, None),
            (8, 1, None),
            (None, 1, "profiles"),
            (None, 1, "fleet"),
        ):
            with self.subTest(restart_at=restart_at, repeats=repeats, changed_file=changed_file):
                store = ProfileStore(self.cfg.profiles_path, load=False)
                for spec in self.cfg.engines:
                    store.put(profile(spec.iid, generation_digest=digest))
                fleet_path = self.cfg.profiles_path.parent / "fleet.json"
                self.cfg.save(fleet_path)
                evidence_path = fleet_path.parent / "mesh.json"
                evidence_path.unlink(missing_ok=True)
                snapshots = 0

                async def snapshot(
                    cfg,
                    iid,
                    restart_at=restart_at,
                    changed_file=changed_file,
                    fleet_path=fleet_path,
                    key=None,
                ):
                    nonlocal snapshots
                    restarted = iid == "e0" and restart_at is not None and snapshots >= restart_at
                    transfers = snapshots // 4 + (snapshots % 4 >= 2)
                    snapshots += 1
                    if changed_file is not None and snapshots == 5:
                        path = cfg.profiles_path if changed_file == "profiles" else fleet_path
                        path.write_text(path.read_text() + "\n")
                    return {
                        "iid": iid,
                        "engine_version": "0.29.0",
                        "process_start_time_seconds": 101.0 if restarted else 100.0,
                        "attestation_digest": "sha256:" + "b" * 64 if restarted else digest,
                        "transfer_count": transfers,
                        "transfer_seconds_sum": transfers * 0.2,
                    }

                async def output(*args, **kwargs):
                    yield [parse_event('data: {"choices":[{"text":"x","token_ids":[1]}]}')]

                result = NixlConnector().prefill_result(
                    {"kv_transfer_params": {"remote_engine_id": "e0", "remote_block_ids": [0]}},
                    url=self.cfg.engines[0].url,
                    endpoint="/v1/completions",
                    request_id="request",
                )
                client = HandoffClient(
                    prefill=AsyncMock(return_value=result), decode=output, aclose=AsyncMock()
                )
                report = Report()
                with ExitStack() as stack:
                    stack.enter_context(
                        patch.object(preflight, "EngineClient", return_value=client)
                    )
                    for name, value in (
                        ("reach", {"e0", "e3"}),
                        ("contract", set()),
                        ("model", set()),
                        ("pace", set()),
                        ("tokenize", None),
                        ("hca", {}),
                        ("produce", {"e0": result, "e3": result}),
                    ):
                        stack.enter_context(
                            patch.object(
                                preflight, f"gate_{name}", new=AsyncMock(return_value=value)
                            )
                        )
                    stack.enter_context(
                        patch.object(
                            profiles,
                            "read_generation",
                            new=AsyncMock(return_value=GenerationEvidence(digest, {}, 100.0)),
                        )
                    )
                    stack.enter_context(
                        patch.object(transfer, "pair_snapshot", new=AsyncMock(side_effect=snapshot))
                    )
                    stack.enter_context(
                        patch.object(evidence, "pair_snapshot", new=AsyncMock(side_effect=snapshot))
                    )
                    code = await preflight.run(
                        self.cfg,
                        mesh=True,
                        skip_kv=False,
                        repeats=repeats,
                        report=report,
                        evidence_out=evidence_path,
                        fleet_path=fleet_path,
                    )
                    saved = json.loads(evidence_path.read_text())
                    if restart_at is None and changed_file is None:
                        self.assertEqual(code, 0, report.failed)
                        self.assertEqual(saved["status"], "passed")
                        self.assertEqual(
                            await evidence.verify_directed_kv_evidence(
                                self.cfg, fleet_path, evidence_path
                            ),
                            [],
                        )
                    else:
                        self.assertEqual(code, 1)
                        self.assertEqual(saved["status"], "failed")
                        if restart_at == 4:
                            self.assertTrue(
                                any("differs across directed KV probes" in p for p in report.failed)
                            )
                        elif restart_at == 0:
                            self.assertTrue(
                                any("profile generation differs" in p for p in report.failed)
                            )
                        elif changed_file is not None:
                            self.assertTrue(
                                any(
                                    "changed during directed KV qualification" in p
                                    for p in report.failed
                                )
                            )
                client.aclose.assert_awaited_once()
