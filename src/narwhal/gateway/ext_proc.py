"""Envoy ext_proc service that routes each request to the router holding the Lease."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import grpc
from envoy.config.core.v3 import base_pb2
from envoy.extensions.filters.http.ext_proc.v3 import processing_mode_pb2
from envoy.service.ext_proc.v3 import external_processor_pb2 as pb
from envoy.service.ext_proc.v3 import external_processor_pb2_grpc as pb_grpc
from envoy.type.v3 import http_status_pb2
from google.protobuf import struct_pb2
from grpc_health.v1 import health, health_pb2, health_pb2_grpc

from .picker import Pick, Picker

log = logging.getLogger("narwhal.gateway.ext_proc")

SERVICE = "envoy.service.ext_proc.v3.ExternalProcessor"
# Header and metadata names of the Gateway API Inference Extension endpoint picker protocol.
DESTINATION = "x-gateway-destination-endpoint"
METADATA_NAMESPACE = "envoy.lb"
SUBSET_NAMESPACE = "envoy.lb.subset_hint"
SUBSET = "x-gateway-destination-endpoint-subset"
LIVENESS = "liveness"
READINESS = "readiness"
READY_SERVICES = ("", READINESS, SERVICE)
STREAMED = processing_mode_pb2.ProcessingMode.FULL_DUPLEX_STREAMED
NO_ROUTER = "no_router"


def subset(request: Any) -> list[str] | None:
    """Endpoint subset hint of a request, or None when the gateway sent none."""
    namespaces = request.metadata_context.filter_metadata
    if SUBSET_NAMESPACE not in namespaces:
        return None
    hint = namespaces[SUBSET_NAMESPACE].fields
    if SUBSET not in hint:
        return None
    return [value.string_value for value in hint[SUBSET].list_value.values]


def _header(key: str, value: str) -> Any:
    return base_pb2.HeaderValueOption(
        header=base_pb2.HeaderValue(key=key, raw_value=value.encode()),
        append_action=base_pb2.HeaderValueOption.OVERWRITE_IF_EXISTS_OR_ADD,
    )


def routed(destination: str) -> Any:
    """Response that sends the request to a destination endpoint."""
    metadata = struct_pb2.Struct()
    metadata.update({METADATA_NAMESPACE: {DESTINATION: destination}})
    return pb.ProcessingResponse(
        request_headers=pb.HeadersResponse(
            response=pb.CommonResponse(
                header_mutation=pb.HeaderMutation(set_headers=[_header(DESTINATION, destination)])
            )
        ),
        dynamic_metadata=metadata,
    )


def refused(reason: str) -> Any:
    """Immediate HTTP 503 response with the reason no router was picked."""
    body = {
        "error": {
            "message": "No router holds the fleet's Lease and is ready",
            "type": NO_ROUTER,
            "code": NO_ROUTER,
            "reason": reason,
        }
    }
    return pb.ProcessingResponse(
        immediate_response=pb.ImmediateResponse(
            status=http_status_pb2.HttpStatus(code=http_status_pb2.ServiceUnavailable),
            headers=pb.HeaderMutation(
                set_headers=[
                    _header("content-type", "application/json"),
                    _header("retry-after", "1"),
                ]
            ),
            body=json.dumps(body).encode(),
            details=f"narwhal_{NO_ROUTER}_{reason}",
        )
    )


def _body(field: str, chunk: Any, streamed: bool) -> Any:
    common = pb.CommonResponse()
    if streamed:
        common.body_mutation.streamed_response.body = chunk.body
        common.body_mutation.streamed_response.end_of_stream = chunk.end_of_stream
    return pb.ProcessingResponse(**{field: pb.BodyResponse(response=common)})


class Processor(pb_grpc.ExternalProcessorServicer):
    """Servicer of ext_proc that picks the router for each request."""

    def __init__(self, picker: Picker, hold_s: float = 0.0, interval_s: float = 0.05) -> None:
        self.picker = picker
        self.hold_s = hold_s
        self.interval_s = interval_s

    async def choose(self, hint: list[str] | None) -> Pick:
        """Pick a router, and hold the request up to the hold time while none is ready."""
        found = self.picker.pick(hint, count=False)
        held = False
        if found.reason and self.hold_s > 0:
            held = True
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.hold_s
            while found.reason and loop.time() < deadline:
                await asyncio.sleep(min(self.interval_s, max(deadline - loop.time(), 0.0)))
                found = self.picker.pick(hint, count=False)
        self.picker.record(found, held=held)
        return found

    async def Process(self, requests: AsyncIterator[Any], context: Any) -> AsyncIterator[Any]:
        """Answer the ext_proc messages of one HTTP request."""
        request_streamed = response_streamed = True
        async for request in requests:
            if request.HasField("protocol_config"):
                config = request.protocol_config
                request_streamed = config.request_body_mode == STREAMED
                response_streamed = config.response_body_mode == STREAMED
            kind = request.WhichOneof("request")
            if kind == "request_headers":
                found = await self.choose(subset(request))
                if found.reason:
                    log.debug("no router: %s (holder %r)", found.reason, found.router)
                    yield refused(found.reason)
                    return
                yield routed(found.endpoint)
            elif kind == "request_body":
                yield _body("request_body", request.request_body, request_streamed)
            elif kind == "response_body":
                yield _body("response_body", request.response_body, response_streamed)
            elif kind == "response_headers":
                yield pb.ProcessingResponse(response_headers=pb.HeadersResponse())
            elif kind in ("request_trailers", "response_trailers"):
                yield pb.ProcessingResponse(**{kind: pb.TrailersResponse()})


class Health:
    """Liveness and readiness of the picker for the gRPC health service."""

    def __init__(self) -> None:
        self.servicer = health.aio.HealthServicer()
        self.ready: bool | None = None

    async def start(self) -> None:
        """Report liveness as serving and readiness as not serving."""
        await self.servicer.set(LIVENESS, health_pb2.HealthCheckResponse.SERVING)
        await self.update(False)

    async def update(self, ready: bool) -> None:
        """Set the readiness reported by the health service."""
        if ready == self.ready:
            return
        self.ready = ready
        status = (
            health_pb2.HealthCheckResponse.SERVING
            if ready
            else health_pb2.HealthCheckResponse.NOT_SERVING
        )
        for service in READY_SERVICES:
            await self.servicer.set(service, status)


def server(
    picker: Picker, health_service: Health, address: str, hold_s: float = 0.0
) -> tuple[Any, int]:
    """Server for gRPC with the ext_proc and health services, and its listening port."""
    found = grpc.aio.server()
    pb_grpc.add_ExternalProcessorServicer_to_server(Processor(picker, hold_s), found)
    health_pb2_grpc.add_HealthServicer_to_server(health_service.servicer, found)
    port = found.add_insecure_port(address)
    if not port:
        raise OSError(f"cannot listen on {address}")
    return found, port
