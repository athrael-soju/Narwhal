"""A colocated sglang fleet and its workload for the profiling tests."""

import asyncio
import contextlib
import io
import json
from contextlib import redirect_stdout
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import httpx

from narwhal.backends.sglang.connector import FAKE_BOOTSTRAP_HOST
from narwhal.config.model import SharedDeviceAllocation
from narwhal.profiling.generation import GenerationEvidence
from narwhal.profiling.probe import fleet as fleet_probe
from narwhal.profiling.probe import neighbours as neighbours_probe
from narwhal.profiling.probe import pairing as pairing_probe
from narwhal.profiling.probe.neighbours import ColocatedWorkload
from narwhal.types import Role
from tests.fixtures import fleet
from tests.wire import routed

WORKLOAD = ColocatedWorkload(200, 200, 32, 32, 4)


class SglangGroup:
    """SGLang engines on one GPU that refuse a switch or cache reset while busy.

    Like SGLang, an engine keeps serving a request after its client goes away.
    """

    def __init__(self, cfg):
        hosts = [httpx.URL(spec.url).host for spec in cfg.engines]
        # Each engine launches as prefill.
        self.roles = dict.fromkeys(hosts, Role.PREFILL)
        self.inflight = dict.fromkeys(hosts, 0)
        self.received = []
        self.busy_controls = []
        self.flush_timeouts = []
        self.serving = set()

    def counts(self):
        return tuple(
            sum(role is wanted for role in self.roles.values())
            for wanted in (Role.PREFILL, Role.DECODE)
        )

    async def handle(self, request):
        host, path = request.url.host, request.url.path
        if path == "/server_info":
            return httpx.Response(
                200, json={"internal_states": [{"disaggregation_mode": self.roles[host].value}]}
            )
        if path in ("/pd_role_switch", "/flush_cache"):
            if any(self.inflight.values()):
                self.busy_controls.append((host, path, dict(self.inflight)))
            if path == "/pd_role_switch":
                self.roles[host] = Role(json.loads(request.content)["new_role"])
                return httpx.Response(200, json={"success": True})
            self.flush_timeouts.append(request.url.params.get("timeout"))
            return httpx.Response(200)
        if path == "/health":
            return httpx.Response(200)
        body = json.loads(request.content)
        role = self.roles[host]
        self.received.append(
            {
                "host": host,
                "role": role,
                "prompt": body["prompt"],
                "fake": body.get("bootstrap_host") == FAKE_BOOTSTRAP_HOST,
                "room": body.get("bootstrap_room"),
            }
        )
        self.inflight[host] += 1

        async def serve():
            try:
                await asyncio.sleep(0.02 if body["prompt"] == "neighbour" else 0.002)
            finally:
                self.inflight[host] -= 1

        task = asyncio.ensure_future(serve())
        self.serving.add(task)
        task.add_done_callback(self.serving.discard)
        await asyncio.shield(task)
        tokens = 1 if role is Role.PREFILL else body["max_tokens"]
        usage = {"choices": [{"text": "x"}], "usage": {"completion_tokens": tokens}}
        return httpx.Response(200, stream=Body(usage))


def split_fleet(root, prefill):
    cfg = fleet(root, engines=("e0", "e1", "e2", "e3"))
    cfg.backend, cfg.connector = "sglang", "mooncake"
    cfg.engines = [
        replace(
            spec,
            shared_device=GROUP,
            role=Role.PREFILL if index < prefill else Role.DECODE,
        )
        for index, spec in enumerate(cfg.engines)
    ]
    cfg.profiles_path = root / f"profiles-{prefill}p.json"
    return cfg


@contextlib.contextmanager
def sglang_engines(cfg, group, measured):
    """Serve `cfg`'s engines from `group` and measure each target with `measured`."""
    launches = {
        spec.iid: {"bootstrap": {"bootstrap_host": f"10.0.0.{index}", "bootstrap_port": 8998}}
        for index, spec in enumerate(cfg.engines)
    }
    with (
        colocated_run(group.handle, measured),
        patch.object(pairing_probe, "attested_launches", AsyncMock(return_value=launches)),
    ):
        yield


GROUP = SharedDeviceAllocation("gpu-0", "uuid", 0.2, 0.2)


class Body(httpx.AsyncByteStream):
    """A response body read off the wire, so the client closes it after reading."""

    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    async def __aiter__(self):
        yield self.payload


@contextlib.contextmanager
def colocated_run(handler, measured):
    """Serve every engine request from `handler` and measure each target with `measured`."""
    with (
        patch.object(httpx, "AsyncClient", routed(handler)),
        patch.object(httpx, "AsyncHTTPTransport", return_value=httpx.MockTransport(handler)),
        patch.object(fleet_probe, "engine_context_limit", AsyncMock(return_value=16384)),
        patch.object(neighbours_probe, "engine_context_limit", AsyncMock(return_value=16384)),
        patch.object(neighbours_probe, "make_prompt", AsyncMock(return_value=("neighbour", 32))),
        patch.object(
            fleet_probe,
            "read_generation",
            AsyncMock(return_value=GenerationEvidence("sha256:" + "a" * 64, {}, 100.0)),
        ),
        patch.object(fleet_probe, "profile_instance", side_effect=measured),
        redirect_stdout(io.StringIO()),
    ):
        yield
