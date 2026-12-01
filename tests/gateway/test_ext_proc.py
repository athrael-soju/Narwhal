"""The endpoint picker's ext_proc stream, health service and metrics listener.

The tests use real sockets and a real gRPC client, as a gateway's Envoy drives them.
"""

import asyncio
import json
import unittest

import grpc
from envoy.config.core.v3 import base_pb2
from envoy.extensions.filters.http.ext_proc.v3 import processing_mode_pb2
from envoy.service.ext_proc.v3 import external_processor_pb2 as pb
from envoy.service.ext_proc.v3 import external_processor_pb2_grpc as pb_grpc
from google.protobuf import struct_pb2
from grpc_health.v1 import health_pb2, health_pb2_grpc

from narwhal.gateway import ext_proc, metrics
from narwhal.gateway import picker as p
from tests.gateway.test_picker import PODS, Clock, endpoint, lease, pod

FULL_DUPLEX = processing_mode_pb2.ProcessingMode.FULL_DUPLEX_STREAMED
BUFFERED = processing_mode_pb2.ProcessingMode.BUFFERED


def headers(*pairs, end=False, mode=FULL_DUPLEX, subset=None):
    request = pb.ProcessingRequest(
        request_headers=pb.HttpHeaders(
            headers=base_pb2.HeaderMap(
                headers=[base_pb2.HeaderValue(key=k, raw_value=v.encode()) for k, v in pairs]
            ),
            end_of_stream=end,
        ),
        protocol_config=pb.ProtocolConfiguration(request_body_mode=mode, response_body_mode=mode),
    )
    if subset is not None:
        hint = struct_pb2.Struct()
        hint.update({ext_proc.SUBSET: subset})
        request.metadata_context.filter_metadata[ext_proc.SUBSET_NAMESPACE].CopyFrom(hint)
    return request


def body(field, data, end):
    return pb.ProcessingRequest(**{field: pb.HttpBody(body=data, end_of_stream=end)})


class Rig:
    """A picker serving on a free loopback port, and a channel to it."""

    def __init__(self, hold_s=0.0):
        self.clock = Clock()
        self.picker = p.Picker(PODS, 8000, clock=self.clock)
        self.health = ext_proc.Health()
        self.hold_s = hold_s

    async def __aenter__(self):
        await self.health.start()
        self.server, port = ext_proc.server(self.picker, self.health, "127.0.0.1:0", self.hold_s)
        await self.server.start()
        self.channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        self.stub = pb_grpc.ExternalProcessorStub(self.channel)
        self.health_stub = health_pb2_grpc.HealthStub(self.channel)
        return self

    async def __aexit__(self, *exc):
        await self.channel.close()
        await self.server.stop(None)

    def hold(self, holder="router-0"):
        for name in PODS:
            self.picker.observe_pod(name, pod(name))
        self.picker.observe_lease(lease(holder, version="11"), written=True)

    async def exchange(self, requests):
        """Send `requests` one at a time, as Envoy does, and collect every response."""
        call = self.stub.Process()
        responses = []
        for request in requests:
            await call.write(request)
            responses.append(await call.read())
            if responses[-1].HasField("immediate_response"):
                break
        await call.done_writing()
        while (extra := await call.read()) is not grpc.aio.EOF:
            responses.append(extra)
        self.status = await call.code()
        return responses

    async def check(self, service):
        reply = await self.health_stub.Check(health_pb2.HealthCheckRequest(service=service))
        return reply.status


def run(test):
    asyncio.run(test())


def destination(response):
    mutation = response.request_headers.response.header_mutation
    [option] = mutation.set_headers
    metadata = response.dynamic_metadata.fields[ext_proc.METADATA_NAMESPACE].struct_value
    return option, metadata.fields[ext_proc.DESTINATION].string_value


class ExtProcTests(unittest.TestCase):
    def test_a_streamed_completion_goes_to_the_holder_and_back_unchanged(self):
        async def test():
            async with Rig() as rig:
                rig.hold()
                prompt = json.dumps({"model": "m", "prompt": "hi"}).encode()
                responses = await rig.exchange(
                    [
                        headers(
                            (":method", "POST"),
                            (":path", "/v1/completions"),
                            (ext_proc.DESTINATION, endpoint("router-1")),
                        ),
                        body("request_body", prompt[:5], False),
                        body("request_body", prompt[5:], True),
                        pb.ProcessingRequest(response_headers=pb.HttpHeaders()),
                        body("response_body", b"data: one\n\n", False),
                        body("response_body", b"data: [DONE]\n\n", True),
                        pb.ProcessingRequest(response_trailers=pb.HttpTrailers()),
                    ]
                )
                self.assertEqual(rig.status, grpc.StatusCode.OK)
                kinds = [r.WhichOneof("response") for r in responses]
                self.assertEqual(
                    kinds,
                    [
                        "request_headers",
                        "request_body",
                        "request_body",
                        "response_headers",
                        "response_body",
                        "response_body",
                        "response_trailers",
                    ],
                )
                option, metadata = destination(responses[0])
                # The client's own destination header is replaced, not appended to.
                self.assertEqual(option.header.key, ext_proc.DESTINATION)
                self.assertEqual(option.header.raw_value.decode(), endpoint("router-0"))
                self.assertEqual(
                    option.append_action, base_pb2.HeaderValueOption.OVERWRITE_IF_EXISTS_OR_ADD
                )
                self.assertEqual(metadata, endpoint("router-0"))
                streamed = [
                    r.request_body.response.body_mutation.streamed_response for r in responses[1:3]
                ]
                self.assertEqual(b"".join(s.body for s in streamed), prompt)
                self.assertEqual([s.end_of_stream for s in streamed], [False, True])
                replies = [
                    r.response_body.response.body_mutation.streamed_response for r in responses[4:6]
                ]
                self.assertEqual(
                    [(s.body, s.end_of_stream) for s in replies],
                    [(b"data: one\n\n", False), (b"data: [DONE]\n\n", True)],
                )
                self.assertEqual(rig.picker.picks, {"router-0": 1})

        run(test)

    def test_without_a_ready_holder_the_gateway_answers_503(self):
        async def test():
            async with Rig() as rig:
                rig.hold()
                rig.picker.observe_pod("router-0", pod("router-0", ready=False))
                responses = await rig.exchange(
                    [headers((":method", "POST")), body("request_body", b"{}", True)]
                )
                [response] = responses
                immediate = response.immediate_response
                self.assertEqual(immediate.status.code, 503)
                sent = {
                    o.header.key: o.header.raw_value.decode() for o in immediate.headers.set_headers
                }
                self.assertEqual(sent["retry-after"], "1")
                self.assertEqual(sent["content-type"], "application/json")
                error = json.loads(immediate.body)["error"]
                self.assertEqual(error["code"], "no_router")
                self.assertEqual(error["reason"], p.NOT_READY)
                self.assertEqual(rig.picker.refusals, {p.NOT_READY: 1})
                self.assertEqual(rig.picker.picks, {})

        run(test)

    def test_a_request_waits_for_the_new_holder_during_a_takeover(self):
        async def test():
            async with Rig(hold_s=5.0) as rig:
                rig.hold()
                # The active router's pod is going and router-1 has not taken the Lease yet.
                rig.picker.observe_pod("router-0", pod("router-0", deleting=True))
                call = asyncio.ensure_future(rig.exchange([headers(end=True)]))
                await asyncio.sleep(0.3)
                self.assertFalse(call.done())
                rig.picker.observe_lease(lease("router-1", epoch=2, version="12"), written=True)
                [response] = await call
                self.assertEqual(destination(response)[1], endpoint("router-1"))
                # One request, counted once: picked after it was held.
                self.assertEqual(rig.picker.picks, {"router-1": 1})
                self.assertEqual(rig.picker.refusals, {})
                self.assertEqual(rig.picker.held, 1)

        run(test)

    def test_a_request_held_for_the_whole_window_gets_the_503(self):
        async def test():
            async with Rig(hold_s=0.3) as rig:
                rig.hold()
                rig.picker.observe_pod("router-0", pod("router-0", ready=False))
                started = asyncio.get_running_loop().time()
                [response] = await rig.exchange([headers(end=True)])
                waited = asyncio.get_running_loop().time() - started
                self.assertEqual(response.immediate_response.status.code, 503)
                self.assertGreaterEqual(waited, 0.3)
                self.assertEqual(rig.picker.refusals, {p.NOT_READY: 1})
                self.assertEqual(rig.picker.held, 1)
                # A request that finds the holder ready is not held.
                rig.picker.observe_pod("router-0", pod("router-0"))
                await rig.exchange([headers(end=True)])
                self.assertEqual(rig.picker.held, 1)

        run(test)

    def test_the_gateways_subset_hint_is_honoured(self):
        async def test():
            async with Rig() as rig:
                rig.hold()
                inside = await rig.exchange([headers(end=True, subset=[endpoint("router-0")])])
                self.assertEqual(destination(inside[0])[1], endpoint("router-0"))
                outside = await rig.exchange([headers(end=True, subset=[endpoint("router-1")])])
                self.assertEqual(outside[0].immediate_response.status.code, 503)

        run(test)

    def test_a_buffered_body_goes_back_without_a_mutation(self):
        async def test():
            async with Rig() as rig:
                rig.hold()
                responses = await rig.exchange(
                    [headers(mode=BUFFERED), body("request_body", b"{}", True)]
                )
                self.assertFalse(responses[1].request_body.response.HasField("body_mutation"))

        run(test)

    def test_health_follows_the_pickers_readiness(self):
        async def test():
            async with Rig() as rig:
                serving = health_pb2.HealthCheckResponse.SERVING
                not_serving = health_pb2.HealthCheckResponse.NOT_SERVING
                self.assertEqual(await rig.check(ext_proc.LIVENESS), serving)
                for service in ext_proc.READY_SERVICES:
                    self.assertEqual(await rig.check(service), not_serving)
                rig.hold()
                rig.picker.observe_lease(None, written=True)
                await rig.health.update(rig.picker.synced)
                # Ready once the watches read everything, whether or not a router holds the Lease.
                # Without a holder, the picker answers each request with 503.
                for service in ext_proc.READY_SERVICES:
                    self.assertEqual(await rig.check(service), serving)

        run(test)

    def test_the_metrics_listener_serves_only_metrics(self):
        async def test():
            picker = p.Picker(PODS, 8000)
            server = await metrics.serve(picker, 0, "127.0.0.1")
            port = server.sockets[0].getsockname()[1]

            async def get(path):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(f"GET {path} HTTP/1.1\r\nhost: x\r\n\r\n".encode())
                await writer.drain()
                reply = await reader.read()
                writer.close()
                return reply.decode()

            try:
                found = await get("/metrics")
                self.assertTrue(found.startswith("HTTP/1.1 200 OK\r\n"))
                self.assertIn("narwhal_endpoint_picker_synced 0\n", found)
                self.assertTrue((await get("/")).startswith("HTTP/1.1 404"))
            finally:
                server.close()
                await server.wait_closed()

        run(test)


if __name__ == "__main__":
    unittest.main()
