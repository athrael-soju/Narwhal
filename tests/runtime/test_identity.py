"""Tests for the router's signature check of the attestations of engines in service."""

from __future__ import annotations

import errno

import httpx
import pytest

from narwhal.config import EngineSpec
from narwhal.engines.attestation import AttestationDocument, EngineIdentity, make_attestation
from narwhal.engines.attestation import sign_attestation as sign
from narwhal.runtime.lifecycle.identity import attest_member, check_process_identities

from ..conftest import ATTESTATION_KEY
from .conftest import ENGINES

pytestmark = pytest.mark.anyio
STARTED = 1_700_000_000.5
# A nonce that a router sent in an earlier read, recorded with the reply.
RECORDED = "1e" * 32


def sidecar_url(iid: str) -> str:
    """Attestation URL of an engine of the test fleet."""
    return f"http://{iid}:8010/v1/attestation"


def engine_url(url: str) -> str:
    """URL of the engine whose sidecar has an attestation URL."""
    return url.replace(":8010/v1/attestation", ":8000")


def signed(payload: dict, nonce: str | None, url: str, engine: str | None = None) -> dict:
    """Payload signed with the fleet's key."""
    return sign(payload, ATTESTATION_KEY.encode(), nonce, url, engine or engine_url(url))


def bad_signature(payload: dict, nonce: str | None, url: str) -> dict:
    """Payload whose signature was changed."""
    reply = signed(payload, nonce, url)
    reply["signature"]["hmac_sha256"] = "0" * 64
    return reply


SIGNERS = {
    "unsigned": lambda payload, nonce, url: payload,
    "bad-signature": bad_signature,
    "another-key": lambda payload, nonce, url: sign(
        payload, b"6b" * 32, nonce, url, engine_url(url)
    ),
    "replayed": lambda payload, nonce, url: signed(payload, RECORDED, url),
    "relayed": lambda payload, nonce, url: signed(payload, nonce, sidecar_url("d1")),
    "another-engine": lambda payload, nonce, url: signed(payload, nonce, url, "http://d9:8000"),
}


@pytest.fixture
def engine_requests() -> list[httpx.Request]:
    """Requests that the fake engines and sidecars received."""
    return []


@pytest.fixture
def serve(contract, engine_requests):
    """Make a transport for engines whose sidecars sign their attestation with a signer."""
    sources = dict.fromkeys(contract.fields(), "launch")
    document = AttestationDocument(contract, sources, {"args": []})
    payload = make_attestation(document, EngineIdentity(contract.engine_version, STARTED))

    def make(signer) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            engine_requests.append(request)
            if request.url.path == "/v1/attestation":
                url = str(request.url.copy_with(query=None))
                return httpx.Response(
                    200, json=signer(payload, request.url.params.get("nonce"), url)
                )
            if request.url.path == "/version":
                return httpx.Response(200, json={"version": contract.engine_version})
            if request.url.path == "/metrics":
                return httpx.Response(200, text=f"process_start_time_seconds {STARTED}\n")
            return httpx.Response(404)

        return httpx.MockTransport(handle)

    return make


@pytest.fixture
def attested_router(make_router, contract, attestation_key, monkeypatch):
    """Make a router of attested engines with an engine key, over a transport."""
    monkeypatch.setenv("NARWHAL_TEST_ENGINE_KEY", "c3" * 32)

    def make(transport: httpx.MockTransport):
        engines = [
            EngineSpec(iid, f"http://{iid}:8000", role=role, attestation_url=sidecar_url(iid))
            for iid, role in ENGINES
        ]
        return make_router(
            transport,
            engines=engines,
            engine_contract=contract,
            attestation_key_path=attestation_key,
            engine_api_key_env="NARWHAL_TEST_ENGINE_KEY",
        )

    return make


async def test_a_signed_attestation_over_the_router_nonce_passes(attested_router, serve):
    router = attested_router(serve(signed))

    attested = await attest_member(router, router.membership.spec("d0"))

    assert attested.failures == ()
    assert attested.identity.process_start_time_seconds == STARTED


@pytest.mark.parametrize("signer", sorted(SIGNERS))
async def test_an_engine_whose_attestation_signature_fails_leaves_placement_without_the_key(
    attested_router, serve, engine_requests, signer
):
    router = attested_router(serve(SIGNERS[signer]))
    router.trust.grant("http://d0:8000", STARTED)

    excluded = await check_process_identities(router, ["d0"])

    assert excluded == ["d0"]
    assert "d0" in router.scheduler.ejected
    assert not router.trust.allows("http://d0:8000")
    assert router.lifecycle.events[-1]["reason"].startswith("attestation: attestation")
    assert engine_requests
    assert all("authorization" not in request.headers for request in engine_requests)


def out_of_descriptors() -> httpx.ConnectError:
    """Connect error that httpx raises when the router has no file descriptor left."""
    error = httpx.ConnectError("All connection attempts failed")
    error.__context__ = OSError(errno.EMFILE, "Too many open files")
    return error


@pytest.mark.parametrize(
    ("error", "excluded"),
    [
        pytest.param(out_of_descriptors, [], id="out-of-descriptors"),
        pytest.param(lambda: httpx.ConnectError("refused"), ["d0"], id="refused"),
    ],
)
async def test_an_identity_check_ejects_only_when_the_engine_fails_it(
    attested_router, error, excluded
):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise error()

    router = attested_router(httpx.MockTransport(refuse))
    router.trust.grant("http://d0:8000", STARTED)

    assert await check_process_identities(router, ["d0"]) == excluded
    assert sorted(router.scheduler.ejected) == excluded
    assert router.trust.allows("http://d0:8000") is not bool(excluded)
