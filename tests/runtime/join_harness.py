"""A router fleet that engines join at runtime."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from narwhal.config import EngineSpec
from narwhal.engines.attestation import (
    AttestationDocument,
    EngineIdentity,
    make_attestation,
)
from narwhal.engines.stream import parse_event
from narwhal.profiling import generation
from narwhal.runtime.lifecycle import readmission
from narwhal.runtime.lifecycle.join import join_engine
from narwhal.serving.app import create_app
from narwhal.types import Role
from tests.fixtures import fleet, profile

NEW = EngineSpec(
    "e6",
    "http://engine-6.invalid:8000",
    role=Role.DECODE,
    attestation_url="http://engine-6.invalid:8000/v1/attestation",
)


class JoinHarness(unittest.IsolatedAsyncioTestCase):
    """A fleet whose engines and a joining candidate answer the join checks."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = fleet(Path(folder.name))
        self.cfg.state_path = Path(folder.name) / "handoff.json"
        self.app = create_app(self.cfg)
        self.router = self.app.state.router
        self.addAsyncCleanup(self.router.engines.aclose)
        self.manager = self.router.lifecycle
        self.starts = {"e0": 100.0, "e3": 100.0, "e6": 200.0}
        self.manager.process_starts = {"e0": 100.0, "e3": 100.0}
        self.responses = {}
        self.requests = []
        self.router.engines.healthy = AsyncMock(return_value=True)
        self.router.engines.prefill = AsyncMock(return_value="descriptor")
        self.router.engines.decode = self.decode
        self.document = AttestationDocument(
            self.cfg.engine_contract, dict.fromkeys(self.cfg.engine_contract.fields(), "fixture")
        )
        for iid in self.starts:
            self.bind_profile(iid)
        self.transport = httpx.MockTransport(self.http)
        self.router.lifecycle_transport = self.transport
        identities = AsyncMock(side_effect=self.identity)
        for module in (readmission, generation):
            patcher = patch.object(module, "fetch_spec_identity", identities)
            patcher.start()
            self.addCleanup(patcher.stop)

    def attestation(self, iid, document=None):
        identity = EngineIdentity(self.cfg.engine_contract.engine_version, self.starts[iid])
        return make_attestation(document or self.document, identity)

    def bind_profile(self, iid):
        payload = self.attestation(iid)
        digest = payload.get("launch_digest") or payload["attestation_digest"]
        self.router.profiles.put(profile(iid, generation_digest=digest))

    async def identity(self, cfg, spec, **kwargs):
        return EngineIdentity(self.cfg.engine_contract.engine_version, self.starts[spec.iid])

    async def decode(self, *args, **kwargs):
        yield [parse_event('data: {"choices":[{"token_ids":[1,2],"text":"ok"}]}')]

    def http(self, request):
        for spec in (*self.cfg.engines, NEW, LATER):
            if str(request.url) == spec.attestation_url:
                iid, route, default = spec.iid, "attestation", self.attestation(spec.iid)
                break
            if str(request.url).startswith(spec.url + "/"):
                iid, route = spec.iid, request.url.path
                default = (
                    {"data": [{"id": self.cfg.model}]}
                    if route == "/v1/models"
                    else {"choices": [{"text": "ok"}]}
                )
                break
        else:
            raise AssertionError(f"unexpected request: {request.url}")
        self.requests.append((iid, route))
        response = self.responses.get((iid, route), default)
        if isinstance(response, list):
            response = response.pop(0) if len(response) > 1 else response[0]
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx.Response):
            return response
        return httpx.Response(200, json=response)

    async def join(self, spec=NEW):
        async with self.manager.lock:
            return await join_engine(self.router, spec, transport=self.transport)


LATER = EngineSpec(
    "e7",
    "http://engine-7.invalid:8000",
    role=Role.DECODE,
    attestation_url="http://engine-7.invalid:8000/v1/attestation",
)
