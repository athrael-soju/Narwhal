"""A router fleet whose engines check the API key they are handed."""

from dataclasses import replace

import httpx

from narwhal.config import EngineSpec
from narwhal.engines.attestation import AttestationDocument, EngineIdentity, make_attestation
from narwhal.types import Role

KEY_VARIABLE = "NARWHAL_TEST_ENGINE_KEY"


KEY = "stub-engine-credential"


CANDIDATE = EngineSpec(
    "e6",
    "http://candidate.invalid:8000",
    role=Role.DECODE,
    attestation_url="http://candidate.invalid:8001/v1/attestation",
)


class StubEngine:
    def __init__(self, spec, contract, start, *, honest=True, guarded=False):
        self.spec = spec
        self.contract = contract
        self.start = start
        self.honest = honest
        # A guarded engine answers its version route only with the credential, as SGLang does.
        self.guarded = guarded
        self.down = False
        self.log = []
        self.honesty = {}

    def owns(self, url):
        return any(
            str(url).startswith(base.rstrip("/").rsplit("/v1/", 1)[0] + "/")
            for base in (self.spec.url, self.spec.attestation_url)
        )

    def attestation(self):
        declared = self.contract if self.honest else replace(self.contract, engine_version="9.9")
        document = AttestationDocument(declared, dict.fromkeys(declared.fields(), "stub"))
        return make_attestation(document, EngineIdentity(declared.engine_version, self.start))

    def answer(self, request):
        keyed = request.headers.get("authorization") == f"Bearer {KEY}"
        path = request.url.path
        self.log.append((path, keyed, self.start))
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        version = self.attestation()["engine"]["version"]
        if path == "/v1/attestation":
            self.honesty[self.start] = self.honest
            return httpx.Response(200, json=self.attestation())
        if path == "/v1/process":
            return httpx.Response(200, json={"process_start_time_seconds": self.start})
        if path in ("/version", "/server_info"):
            if self.guarded and not keyed:
                return httpx.Response(401, json={"error": "Unauthorized"})
            return httpx.Response(200, json={"version": version})
        if path == "/metrics":
            return httpx.Response(200, text=f"process_start_time_seconds {self.start}\n")
        if path == "/health":
            return httpx.Response(200)
        if not keyed:
            return httpx.Response(401, json={"error": "Unauthorized"})
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "test-model"}]})
        return httpx.Response(200, json={"choices": [{"text": "ok"}]})

    def keyed(self):
        return [entry for entry in self.log if entry[1]]

    def attested_generations_before(self, index):
        return {start for path, _, start in self.log[:index] if path == "/v1/attestation"}


class Fleet:
    def __init__(self, engines):
        self.engines = {engine.spec.iid: engine for engine in engines}
        self.transport = httpx.MockTransport(self.route)

    def route(self, request):
        for engine in self.engines.values():
            if engine.owns(request.url):
                return engine.answer(request)
        raise AssertionError(f"unexpected request: {request.url}")
