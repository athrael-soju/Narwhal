"""Tests for attestation documents, identity reads and verification against the live engine."""

from __future__ import annotations

import copy
import json
from dataclasses import replace

import httpx
import pytest

from narwhal.backends.sglang.identity import SglangIdentity
from narwhal.backends.trtllm.identity import TrtllmIdentity
from narwhal.backends.vllm.identity import VllmIdentity
from narwhal.contracts import canonical_digest
from narwhal.engines.attestation import (
    AttestationDocument,
    EngineIdentity,
    attest_identity,
    attest_spec,
    attested_launches,
    attested_option,
    fetch_engine_identity,
    make_attestation,
    model_disagreement,
    process_start_over,
    read_attestation,
    read_hca_counters,
    read_process_start,
    read_process_start_of,
    sign_attestation,
    signature_failures,
    verify_attestation,
)

from ..conftest import ATTESTATION_KEY
from .conftest import DIGEST, STARTED, VERSION, routes, vllm_routes

SIDECAR = "http://e0:8010/v1/attestation"
ENGINE = "http://e0:8000"
NONCE = "0f" * 32


def redigest(payload: dict) -> dict:
    """Payload with its attestation digest computed again."""
    body = {key: value for key, value in payload.items() if key != "attestation_digest"}
    return payload | {"attestation_digest": canonical_digest(body)}


def test_a_made_attestation_verifies_against_its_contract_and_identity(
    document, contract, identity
):
    payload = make_attestation(document, identity)

    assert verify_attestation(payload, contract, identity) == []
    assert payload["launch"] == document.launch


def tamper(payload: dict, change) -> dict:
    """Copy of a payload with a change applied."""
    edited = copy.deepcopy(payload)
    change(edited)
    return edited


@pytest.mark.parametrize(
    ("change", "failure"),
    [
        pytest.param(lambda p: p.update(extra=1), "unknown response field", id="unknown-field"),
        pytest.param(lambda p: p.pop("sources"), "missing response field", id="missing-field"),
        pytest.param(lambda p: p.pop("launch_digest"), "launch and launch_digest", id="unpaired"),
        pytest.param(
            lambda p: p["engine"].update(version="9"), "attestation_digest", id="edited-body"
        ),
        pytest.param(lambda p: p.update(schema="other"), "schema", id="schema"),
    ],
)
def test_verify_reports_a_response_that_breaks_the_document_shape(
    document, contract, identity, change, failure
):
    payload = tamper(make_attestation(document, identity), change)

    assert any(failure in problem for problem in verify_attestation(payload, contract, identity))


@pytest.mark.parametrize(
    ("change", "failure"),
    [
        pytest.param(lambda p: p["launch"].update(args=[]), "launch_digest", id="launch"),
        pytest.param(
            lambda p: p["contract"].update(engine_version="9"), "contract.engine_version", id="c"
        ),
        pytest.param(lambda p: p["engine"].update(version="9"), "engine version", id="version"),
        pytest.param(
            lambda p: p["engine"].update(process_start_time_seconds=1.0), "started at", id="start"
        ),
        pytest.param(
            lambda p: p["engine"].update(process_start_time_seconds="x"), "not a number", id="nan"
        ),
        pytest.param(lambda p: p.update(engine=[]), "not an object", id="engine-shape"),
        pytest.param(lambda p: p["sources"].pop("connector"), "sources missing", id="sources"),
    ],
)
def test_verify_reports_evidence_that_differs_from_the_contract_or_live_engine(
    document, contract, identity, change, failure
):
    payload = redigest(tamper(make_attestation(document, identity), change))

    assert any(failure in problem for problem in verify_attestation(payload, contract, identity))


def test_verify_rejects_a_response_that_is_no_object(contract, identity):
    assert verify_attestation([], contract, identity) == ["response is not an object"]


def test_an_attestation_document_loads_back_from_its_file(document, tmp_path):
    path = tmp_path / "attestation.json"
    payload = make_attestation(document, EngineIdentity(VERSION, STARTED))
    raw = {key: payload[key] for key in ("schema", "schema_version", "contract", "sources")}
    path.write_text(json.dumps(raw | {"launch": document.launch}))

    assert AttestationDocument.load(path) == document


@pytest.mark.parametrize(
    ("edit", "named"),
    [
        pytest.param({"schema": "other"}, "schema", id="schema"),
        pytest.param({"extra": 1}, "extra", id="unknown-field"),
        pytest.param({"contract": []}, "contract must be an object", id="contract-shape"),
        pytest.param({"contract.bogus": 1}, "bogus", id="contract-field"),
        pytest.param({"contract.cross_layers_blocks": "yes"}, "cross_layers_blocks", id="bool"),
        pytest.param({"contract.kv_heads": -1}, "kv_heads", id="int"),
        pytest.param({"contract.kv_role": 3}, "kv_role", id="string"),
        pytest.param({"contract.engine_version": ""}, "engine_version", id="no-version"),
        pytest.param({"contract.connector": ""}, "connector", id="no-connector"),
        pytest.param({"contract.enforce_handshake_compat": False}, "enforce_handshake", id="h"),
        pytest.param({"contract.image_digest": "latest"}, "image_digest", id="digest"),
        pytest.param({"sources": []}, "sources", id="sources-shape"),
        pytest.param({"sources.connector": " "}, "sources", id="blank-source"),
        pytest.param({"sources.bogus": "x"}, "bogus", id="unknown-source"),
        pytest.param({"launch": []}, "launch", id="launch-shape"),
    ],
)
def test_load_rejects_an_invalid_attestation_document(document, tmp_path, edit, named):
    raw = {
        "schema": "narwhal.attestation",
        "schema_version": 1,
        "contract": document.contract.fields(),
        "sources": dict(document.sources),
    }
    for dotted, value in edit.items():
        section, _, key = dotted.partition(".")
        if key:
            raw[section][key] = value
        else:
            raw[section] = value
    path = tmp_path / "attestation.json"
    path.write_text(json.dumps(raw))

    with pytest.raises(ValueError, match=named):
        AttestationDocument.load(path)


def test_load_rejects_a_document_that_is_no_object(tmp_path):
    path = tmp_path / "attestation.json"
    path.write_text("[]")

    with pytest.raises(ValueError, match="object"):
        AttestationDocument.load(path)


@pytest.mark.parametrize(
    ("args", "value"),
    [
        (["--max-num-seqs=8"], "8"),
        (["--port", "1", "--max-num-seqs", "16"], "16"),
        (["--max-num-seqs"], ""),
        (["--other", "8"], None),
        ("--max-num-seqs 8", None),
    ],
)
def test_attested_option_reads_a_launch_flag_in_either_form(args, value):
    assert attested_option({"launch": {"args": args}}, "--max-num-seqs") == value


@pytest.mark.parametrize(("args", "limit"), [(["--max-num-seqs", "8"], 8), ([], None)])
def test_a_reader_takes_the_sequence_limit_from_its_launch_flag(args, limit):
    assert VllmIdentity().sequence_limit({"launch": {"args": args}}) == limit


@pytest.mark.parametrize(
    ("launch", "limit"),
    [
        ({"args": ["--max-running-requests", "256"], "max_running_requests": 59}, 59),
        ({"args": ["--max-running-requests", "8"], "max_running_requests": 59}, 8),
        ({"args": ["--max-running-requests", "256"]}, 256),
        ({"args": ["--max-running-requests", "256"], "max_running_requests": True}, 256),
        ({"args": ["--max-running-requests", "256"], "max_running_requests": 0}, 256),
        ({"args": [], "max_running_requests": 59}, 59),
        ({"args": ["--max-running-requests", "256"], "max_running_requests": 1}, 1),
    ],
    ids=["served-lower", "flag-lower", "unrecorded", "boolean", "zero", "no-flag", "one"],
)
def test_sglang_takes_the_lower_of_its_flag_and_its_served_sequence_limit(launch, limit):
    assert SglangIdentity().sequence_limit({"launch": launch}) == limit


def test_model_disagreement_names_the_first_field_and_engines_that_differ():
    models = {
        "e0": {"model_config_sha256": "a", "model_tree_sha256": "t0"},
        "e1": {"model_config_sha256": "a", "model_tree_sha256": "t1"},
    }

    found = model_disagreement(models)

    assert "model_tree_sha256" in found
    assert "e0" in found
    assert "e1" in found
    assert model_disagreement({"e0": models["e0"], "e2": models["e0"]}) == ""


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("answer", "start"),
    [({"process_start_time_seconds": 5}, 5.0), ({"process_start_time_seconds": True}, None)],
    ids=["number", "boolean"],
)
async def test_read_process_start_reads_the_sidecar_process_route(answer, start):
    transport = routes({"/v1/process": answer})

    if start is None:
        with pytest.raises(ValueError, match="/v1/process"):
            await read_process_start(SIDECAR, transport=transport)
    else:
        assert await read_process_start(SIDECAR, transport=transport) == start


COUNTERS = {"device": "mlx5_0", "port": 1, "boot_id": "b", "port_xmit_data": 10}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "counters",
    [
        COUNTERS,
        COUNTERS | {"host": "h", "port_xmit_data": None, "counter_error": "gone"},
        COUNTERS | {"port_xmit_data": None, "counter_error": "e", "counter_missing": True},
    ],
    ids=["counted", "unreadable", "missing"],
)
async def test_read_hca_counters_returns_a_valid_reading(counters):
    assert await read_hca_counters(SIDECAR, transport=routes({"/v1/hca": counters})) == counters


@pytest.mark.anyio
@pytest.mark.parametrize(
    "answer",
    [
        COUNTERS | {"port_xmit_data": -1},
        COUNTERS | {"port_xmit_data": None},
        COUNTERS | {"boot_id": ""},
        COUNTERS | {"counter_missing": False},
    ],
    ids=["negative", "no-error", "no-boot", "false-missing"],
)
async def test_read_hca_counters_rejects_an_invalid_reading(answer):
    with pytest.raises(ValueError, match="no HCA counters"):
        await read_hca_counters(SIDECAR, transport=routes({"/v1/hca": answer}))


@pytest.mark.anyio
async def test_read_hca_counters_is_none_without_a_port_and_names_a_sidecar_failure():
    unavailable = httpx.Response(503, json={"detail": "boot id unreadable"})

    assert await read_hca_counters(SIDECAR, transport=routes({})) is None
    with pytest.raises(ValueError, match="boot id unreadable"):
        await read_hca_counters(SIDECAR, transport=routes({"/v1/hca": unavailable}))


@pytest.mark.anyio
async def test_attest_spec_verifies_the_sidecar_attestation_against_the_live_engine(
    fleet, document, identity
):
    transport = routes(vllm_routes() | {"/v1/attestation": sidecar_reply(document, identity)})

    attested = await attest_spec(fleet, fleet.engines[0], transport=transport)

    assert (attested.identity, attested.failures) == (identity, ())


@pytest.mark.anyio
async def test_attest_spec_reports_a_live_engine_that_restarted(fleet, document, identity):
    payload = make_attestation(document, identity)
    transport = routes(vllm_routes(started=STARTED + 60) | {"/v1/attestation": payload})

    attested = await attest_spec(fleet, fleet.engines[0], transport=transport)

    assert any("started at" in failure for failure in attested.failures)


@pytest.fixture
def guarded(fleet, monkeypatch):
    """SGLang fleet with an engine API key."""
    monkeypatch.setenv("NARWHAL_TEST_KEY", "secret")
    return replace(fleet, backend="sglang", connector="", engine_api_key_env="NARWHAL_TEST_KEY")


@pytest.mark.anyio
async def test_a_guarded_engine_receives_the_key_once_its_attestation_verifies(
    guarded, document, identity
):
    keys: list[str | None] = []

    def server_info(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"version": VERSION})

    transport = routes(
        {
            "/v1/attestation": sidecar_reply(document, identity),
            "/v1/process": {"process_start_time_seconds": STARTED},
            "/server_info": server_info,
        }
    )

    attested = await attest_spec(guarded, guarded.engines[0], transport=transport)

    assert attested.failures == ()
    assert keys == ["Bearer secret"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "copied",
    [make_attestation, lambda document, identity: signed(document, identity)],
    ids=["unsigned", "recorded"],
)
async def test_a_guarded_engine_that_serves_a_copied_attestation_receives_no_key(
    guarded, document, identity, copied
):
    keys: list[str | None] = []

    def server_info(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"version": VERSION})

    transport = routes(
        {
            "/v1/attestation": copied(document, identity),
            "/v1/process": {"process_start_time_seconds": STARTED},
            "/server_info": server_info,
        }
    )

    attested = await attest_spec(guarded, guarded.engines[0], transport=transport)

    assert attested.failures
    assert keys == []


@pytest.mark.anyio
async def test_a_reader_without_the_attestation_key_reads_without_a_nonce(
    fleet, document, identity
):
    nonces: list[str | None] = []

    def attestation(request: httpx.Request) -> httpx.Response:
        nonces.append(request.url.params.get("nonce"))
        return httpx.Response(200, json=make_attestation(document, identity))

    transport = routes(vllm_routes() | {"/v1/attestation": attestation})

    attested = await attest_spec(
        replace(fleet, attestation_key_path=None), fleet.engines[0], transport=transport
    )

    assert (nonces, attested.failures) == ([None], ())


@pytest.mark.anyio
async def test_a_read_that_must_be_signed_fails_without_the_attestation_key(
    fleet, document, identity, tmp_path
):
    asked: list[httpx.Request] = []

    def attestation(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json=make_attestation(document, identity))

    transport = routes(vllm_routes() | {"/v1/attestation": attestation})
    unkeyed = replace(fleet, attestation_key_path=tmp_path / "missing.key")

    with pytest.raises(ValueError, match=r"attestation key file .* is missing"):
        await attest_spec(unkeyed, fleet.engines[0], transport=transport, signed=True)

    assert asked == []


@pytest.mark.anyio
async def test_a_guarded_engine_whose_process_changed_since_trust_receives_no_key(
    guarded, document, identity
):
    transport = routes(
        {
            "/v1/attestation": make_attestation(document, identity),
            "/v1/process": {"process_start_time_seconds": STARTED},
        }
    )

    attested = await attest_spec(
        guarded, guarded.engines[0], transport=transport, trusted_start=STARTED - 1
    )

    assert any("trusted for" in failure for failure in attested.failures)


@pytest.mark.anyio
async def test_attest_spec_needs_a_contract_and_a_sidecar(fleet, guarded, identity, document):
    payload = make_attestation(document, identity)
    transport = routes(vllm_routes() | {"/v1/attestation": payload})
    bare = replace(guarded.engines[0], attestation_url="")

    with pytest.raises(ValueError, match="engine contract"):
        await attest_spec(
            replace(fleet, engine_contract=None), fleet.engines[0], transport=transport
        )
    with pytest.raises(ValueError, match="e0: attestation_url"):
        await read_attestation(bare, timeout_s=1.0)
    with pytest.raises(ValueError, match="e0: attestation_url"):
        await read_process_start_of(guarded, bare, transport=transport)


@pytest.mark.anyio
async def test_the_process_start_comes_from_the_engine_or_its_sidecar(fleet, guarded):
    transport = routes(
        vllm_routes(started=11.0) | {"/v1/process": {"process_start_time_seconds": 22}}
    )

    async with httpx.AsyncClient(transport=transport) as client:
        assert await process_start_over(client, fleet, fleet.engines[0]) == 11.0
        assert await process_start_over(client, guarded, guarded.engines[0]) == 22.0
    assert await read_process_start_of(fleet, fleet.engines[0], transport=transport) == 11.0
    assert await read_process_start_of(guarded, guarded.engines[0], transport=transport) == 22.0


@pytest.mark.anyio
async def test_a_host_start_engine_takes_its_process_start_from_the_given_clock():
    transport = routes({"/version": {"version": VERSION}})

    found = await fetch_engine_identity(
        "http://e0:8000", transport=transport, reader=TrtllmIdentity(), process=lambda: 42.0
    )

    assert found == EngineIdentity(VERSION, 42.0)
    with pytest.raises(ValueError, match="sidecar"):
        await fetch_engine_identity("http://e0:8000", transport=transport, reader=TrtllmIdentity())


@pytest.mark.anyio
async def test_attested_launches_reads_each_engine_launch(fleet):
    transport = routes({"/v1/attestation": {"launch": {"args": ["--x"]}, "digest": DIGEST}})

    launches = await attested_launches(fleet.engines, timeout_s=1.0, transport=transport)

    assert launches == {"e0": {"args": ["--x"]}, "e1": {"args": ["--x"]}}
    bare = [replace(fleet.engines[0], attestation_url="")]
    with pytest.raises(ValueError, match="e0"):
        await attested_launches(bare, timeout_s=1.0, transport=transport)


def sidecar_reply(document, identity):
    """Attestation route of a sidecar that signs over the nonce of each read."""

    def answer(request: httpx.Request) -> httpx.Response:
        nonce = request.url.params.get("nonce")
        return httpx.Response(200, json=signed(document, identity, nonce=nonce))

    return answer


def signed(
    document, identity, *, nonce=NONCE, key=ATTESTATION_KEY, url=SIDECAR, engine=ENGINE
) -> dict:
    """Attestation of the test engine, signed over a nonce for a sidecar URL and an engine URL."""
    return sign_attestation(make_attestation(document, identity), key.encode(), nonce, url, engine)


def bad_signature(document, identity) -> dict:
    """Signed attestation whose signature was changed."""
    payload = signed(document, identity)
    payload["signature"]["hmac_sha256"] = "0" * 64
    return payload


def schema_one(document, identity) -> dict:
    """Attestation in the unsigned schema version 1 that older sidecars serve."""
    return redigest(make_attestation(document, identity) | {"schema_version": 1})


REFUSED = [
    pytest.param(make_attestation, "unsigned", id="unsigned"),
    pytest.param(schema_one, "unsigned (schema_version 1)", id="schema-1"),
    pytest.param(bad_signature, "does not verify", id="bad-signature"),
    pytest.param(lambda d, i: signed(d, i, key="6b" * 32), "does not verify", id="another-key"),
    pytest.param(lambda d, i: signed(d, i, nonce="1e" * 32), "another nonce", id="replayed"),
    pytest.param(
        lambda d, i: signed(d, i, url="http://e1:8010/v1/attestation"),
        "signed for http://e1:8010",
        id="relayed",
    ),
    pytest.param(
        lambda d, i: signed(d, i, engine="http://e9:8000"),
        "signed for the engine at http://e9:8000",
        id="another-engine",
    ),
]


@pytest.mark.anyio
async def test_a_signed_attestation_over_the_router_nonce_verifies(fleet, document, identity):
    transport = routes(vllm_routes())

    attested = await attest_identity(
        fleet, fleet.engines[0], signed(document, identity), transport=transport, nonce=NONCE
    )

    assert (attested.identity, attested.failures) == (identity, ())


@pytest.mark.parametrize(
    ("url", "attestation_url"),
    [
        pytest.param("HTTP://e0:8000", "http://e0:8010/v1/attestation", id="scheme-case"),
        pytest.param("http://e0:8000/?", "http://e0:8010/v1/attestation", id="empty-query"),
        pytest.param("http://e0:8000", "HTTP://e0:8010/v1/attestation?", id="sidecar-url"),
    ],
)
def test_attestation_accepts_a_signature_over_the_normalized_fleet_urls(
    fleet, document, identity, url, attestation_url
):
    engine = replace(fleet.engines[0], url=url, attestation_url=attestation_url)

    failures = signature_failures(fleet, engine, signed(document, identity), NONCE)

    assert failures == []


def test_attestation_accepts_a_signature_over_the_original_fleet_urls(fleet, document, identity):
    url, attestation_url = "HTTP://e0:8000", "HTTP://e0:8010/v1/attestation?"
    engine = replace(fleet.engines[0], url=url, attestation_url=attestation_url)
    payload = signed(document, identity, url=attestation_url, engine=url)

    assert signature_failures(fleet, engine, payload, NONCE) == []


@pytest.mark.anyio
@pytest.mark.parametrize(("make", "failure"), REFUSED)
async def test_an_attestation_whose_signature_fails_is_refused(
    fleet, document, identity, make, failure
):
    transport = routes(vllm_routes())

    attested = await attest_identity(
        fleet, fleet.engines[0], make(document, identity), transport=transport, nonce=NONCE
    )

    assert any(failure in problem for problem in attested.failures)


@pytest.mark.anyio
@pytest.mark.parametrize(("make", "failure"), REFUSED)
async def test_a_guarded_engine_receives_no_key_for_an_attestation_whose_signature_fails(
    guarded, document, identity, make, failure
):
    keys: list[str | None] = []

    def server_info(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"version": VERSION})

    transport = routes(
        {"/v1/process": {"process_start_time_seconds": STARTED}, "/server_info": server_info}
    )
    payload = make(document, identity)

    refused = await attest_identity(
        guarded, guarded.engines[0], payload, transport=transport, nonce=NONCE
    )
    accepted = await attest_identity(
        guarded, guarded.engines[0], signed(document, identity), transport=transport, nonce=NONCE
    )

    assert any(failure in problem for problem in refused.failures)
    assert accepted.failures == ()
    assert keys == ["Bearer secret"]


@pytest.mark.anyio
async def test_a_router_without_its_attestation_key_refuses_every_attestation(
    fleet, document, identity, tmp_path
):
    transport = routes(vllm_routes())
    weak = tmp_path / "weak.key"
    weak.write_text("ab" * 16)

    unset = await attest_identity(
        replace(fleet, attestation_key_path=None),
        fleet.engines[0],
        signed(document, identity),
        transport=transport,
        nonce=NONCE,
    )
    short = await attest_identity(
        replace(fleet, attestation_key_path=weak),
        fleet.engines[0],
        signed(document, identity),
        transport=transport,
        nonce=NONCE,
    )

    assert any("attestation_key_path is not set" in problem for problem in unset.failures)
    assert any(str(weak) in problem for problem in short.failures)


@pytest.mark.anyio
async def test_read_attestation_sends_the_nonce(fleet):
    seen: list[str | None] = []

    def attestation(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params.get("nonce"))
        return httpx.Response(200, json={})

    transport = routes({"/v1/attestation": attestation})

    await read_attestation(fleet.engines[0], timeout_s=1.0, transport=transport, nonce=NONCE)
    await read_attestation(fleet.engines[0], timeout_s=1.0, transport=transport)

    assert seen == [NONCE, None]
