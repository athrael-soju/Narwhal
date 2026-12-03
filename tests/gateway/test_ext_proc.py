"""Test the ext_proc stream that routes each gateway request to the Lease holder."""

from __future__ import annotations

import asyncio
import json

import pytest
from envoy.extensions.filters.http.ext_proc.v3.processing_mode_pb2 import ProcessingMode
from envoy.service.ext_proc.v3 import external_processor_pb2 as pb
from grpc_health.v1.health_pb2 import HealthCheckRequest, HealthCheckResponse

from narwhal.gateway import ext_proc
from narwhal.gateway import picker as p


def headers(**metadata: dict) -> pb.ProcessingRequest:
    """Return a request headers message that carries `metadata` as filter metadata."""
    request = pb.ProcessingRequest(request_headers=pb.HttpHeaders())
    for namespace, fields in metadata.items():
        request.metadata_context.filter_metadata[namespace].update(fields)
    return request


async def process(processor: ext_proc.Processor, *requests: pb.ProcessingRequest) -> list:
    """Return the responses of one `Process` stream to `requests`."""

    async def stream():
        for request in requests:
            yield request

    return [response async for response in processor.Process(stream(), None)]


@pytest.mark.parametrize(("hold_s", "held"), [(0.0, 0), (0.03, 1)], ids=["no-hold", "hold-ends"])
@pytest.mark.anyio
async def test_no_ready_holder_gets_one_503_naming_the_reason_and_the_stream_ends(
    picker, hold_s, held
):
    picker.observe_pod("router-0", None)
    body = pb.ProcessingRequest(request_body=pb.HttpBody(body=b"{}"))

    responses = await process(ext_proc.Processor(picker, hold_s, 0.005), headers(), body)

    refusal = responses[0].immediate_response
    found = {h.header.key: h.header.raw_value.decode() for h in refusal.headers.set_headers}
    error = json.loads(refusal.body)["error"]
    assert (len(responses), refusal.status.code, found["retry-after"]) == (1, 503, "1")
    assert (error["code"], error["reason"]) == ("no_router", p.NOT_READY)
    assert picker.counts() == ({}, {p.NOT_READY: 1}, 0, held)


@pytest.mark.parametrize(
    ("metadata", "reason"),
    [
        ({ext_proc.SUBSET_NAMESPACE: {ext_proc.SUBSET: ["10.0.0.1:8000"]}}, ""),
        ({ext_proc.SUBSET_NAMESPACE: {ext_proc.SUBSET: ["10.0.0.2:8000"]}}, p.OUTSIDE_SUBSET),
        ({ext_proc.SUBSET_NAMESPACE: {"other": "x"}}, ""),
        ({"other.namespace": {ext_proc.SUBSET: ["10.0.0.2:8000"]}}, ""),
    ],
    ids=["holder-in-subset", "holder-outside-subset", "no-subset-key", "other-namespace"],
)
def test_the_gateways_subset_hint_limits_the_pick(picker, metadata, reason):
    assert picker.pick(ext_proc.subset(headers(**metadata))).reason == reason


@pytest.mark.parametrize(
    ("mode", "echoed"),
    [(ProcessingMode.FULL_DUPLEX_STREAMED, b"chunk"), (ProcessingMode.BUFFERED, b"")],
    ids=["streamed", "buffered"],
)
@pytest.mark.anyio
async def test_each_later_message_gets_its_response_and_streamed_bodies_come_back(
    picker, mode, echoed
):
    first = headers()
    first.protocol_config.request_body_mode = first.protocol_config.response_body_mode = mode
    chunk, trailers = pb.HttpBody(body=b"chunk"), pb.HttpTrailers()
    later = {"request_body": chunk, "response_headers": pb.HttpHeaders(), "response_body": chunk}
    later |= {"request_trailers": trailers, "response_trailers": trailers}
    requests = [pb.ProcessingRequest(**{kind: message}) for kind, message in later.items()]

    responses = await process(ext_proc.Processor(picker), first, *requests)

    assert [response.WhichOneof("response") for response in responses[1:]] == list(later)
    for body in (responses[1].request_body, responses[3].response_body):
        assert body.response.body_mutation.streamed_response.body == echoed


@pytest.mark.anyio
async def test_a_held_request_goes_to_a_holder_that_becomes_ready_during_the_hold(picker, pod):
    picker.observe_pod("router-0", None)
    asyncio.get_running_loop().call_later(0.02, picker.observe_pod, "router-0", pod())

    (response,) = await process(ext_proc.Processor(picker, 0.5, 0.005), headers())

    (header,) = response.request_headers.response.header_mutation.set_headers
    metadata = response.dynamic_metadata.fields[ext_proc.METADATA_NAMESPACE].struct_value
    assert header.header.raw_value == b"10.0.0.1:8000"
    assert metadata.fields[ext_proc.DESTINATION].string_value == "10.0.0.1:8000"
    assert picker.counts() == ({"router-0": 1}, {}, 0, 1)


@pytest.mark.anyio
async def test_health_serves_liveness_at_start_and_readiness_after_an_update():
    health = ext_proc.Health()
    checks = [HealthCheckRequest(service=s) for s in (ext_proc.LIVENESS, *ext_proc.READY_SERVICES)]

    await health.start()
    starting = [(await health.servicer.Check(check, None)).status for check in checks]
    await health.update(True)

    serving, not_serving = HealthCheckResponse.SERVING, HealthCheckResponse.NOT_SERVING
    assert starting == [serving, not_serving, not_serving, not_serving]
    assert [(await health.servicer.Check(check, None)).status for check in checks] == [serving] * 4
