"""Tests for the witness: request gate, lease operations, state file, metrics and command."""

from __future__ import annotations

import http.client
import json
import socket
import threading

import pytest

from narwhal.runtime.control_token import ROUTER_TOKEN_ENV
from narwhal.runtime.witness import (
    NONCE_HEADER,
    SIGNATURE_HEADER,
    STARTED_FIELD,
    STARTED_REFUSAL,
    Gate,
    StateError,
    StateFile,
    Witness,
    WitnessServer,
    answer_signature,
    main,
    respond,
    signed_headers,
)

MAX_TTL = 30.0


def acquire(witness, holder="router-a:1", ttl_s=5.0, **fields):
    """Answer of the witness to an acquire request."""
    return witness.handle("acquire", json.dumps({"holder": holder, "ttl_s": ttl_s, **fields}))


def renew(witness, epoch, holder="router-a:1", ttl_s=5.0):
    """Answer of the witness to a renew request."""
    return witness.handle("renew", json.dumps({"holder": holder, "epoch": epoch, "ttl_s": ttl_s}))


def release(witness, epoch, holder="router-a:1"):
    """Answer of the witness to a release request."""
    return witness.handle("release", json.dumps({"holder": holder, "epoch": epoch}))


def test_gate_accepts_a_request_the_control_token_signed_just_now(token, wall):
    gate = Gate(token, wall_clock=wall)
    body = b'{"holder": "a"}'

    headers = signed_headers(token, "POST", "/lease/acquire", body, at=wall.now)

    assert gate.problem("POST", "/lease/acquire", headers, body) is None


@pytest.mark.parametrize(
    ("change", "match"),
    [
        pytest.param({"token": "cd" * 32}, "does not match", id="other-token"),
        pytest.param({"path": "/lease/release"}, "does not match", id="other-path"),
        pytest.param({"at": -31.0}, "clock", id="too-old"),
        pytest.param({"at": 31.0}, "clock", id="too-far-ahead"),
        pytest.param({"at": -1.0}, "before the witness started", id="signed-before-start"),
    ],
)
def test_gate_refuses_a_request_not_signed_for_this_witness_now(token, wall, change, match):
    gate = Gate(token, wall_clock=wall)
    signer = change.get("token", token)
    path = change.get("path", "/lease/acquire")
    headers = signed_headers(signer, "POST", path, b"{}", at=wall.now + change.get("at", 0.0))

    assert match in gate.problem("POST", "/lease/acquire", headers, b"{}")


def test_gate_answers_a_read_signed_before_it_started(token, wall):
    gate = Gate(token, wall_clock=wall)
    headers = signed_headers(token, "GET", "/lease", b"", at=wall.now - 1.0)

    assert gate.problem("GET", "/lease", headers, b"") is None


def test_gate_refuses_an_unsigned_request(token, wall):
    assert "sign the request" in Gate(token, wall_clock=wall).problem("GET", "/lease", {}, b"")


def test_gate_refuses_a_replayed_nonce(token, wall):
    gate = Gate(token, wall_clock=wall)
    headers = signed_headers(token, "GET", "/lease", b"", at=wall.now)
    gate.problem("GET", "/lease", headers, b"")

    assert "nonce" in gate.problem("GET", "/lease", headers, b"")


def test_a_witness_without_state_grants_nothing_for_its_max_ttl(make_witness, tmp_path, clock):
    witness = make_witness(StateFile(tmp_path / "lease.json"), max_ttl_s=MAX_TTL)

    refused = acquire(witness)
    clock.advance(MAX_TTL)
    granted = acquire(witness, after_epoch=7)

    assert refused.status == 409
    assert "without its state" in refused.body["error"]
    assert refused.body["hold_s"] == MAX_TTL
    assert granted.status == 200
    assert granted.body["epoch"] == 8


def test_acquire_of_a_free_lease_grants_the_next_epoch_and_saves_it(witness, witness_state):
    answer = acquire(witness, holder="router-b:2")

    assert answer.status == 200
    assert answer.body == {
        "epoch": 5,
        "holder": "router-b:2",
        "router": "router-b",
        "ttl_s": 5.0,
        "remaining_s": 5.0,
        "hold_s": 0.0,
    }
    assert witness_state.load() == {
        "epoch": 5,
        "holder": "router-b:2",
        "ttl_s": 5.0,
        "released": False,
    }


def test_acquire_is_refused_while_another_holder_lease_lasts(witness, clock):
    acquire(witness, holder="router-a:1")
    clock.advance(4.9)

    answer = acquire(witness, holder="router-b:1")

    assert answer.status == 409
    assert answer.body["holder"] == "router-a:1"
    assert "another router" in answer.body["error"]


def test_acquire_after_expiry_grants_a_new_epoch(witness, clock):
    acquire(witness, holder="router-a:1")
    clock.advance(5.0)

    answer = acquire(witness, holder="router-b:1")

    assert (answer.status, answer.body["epoch"]) == (200, 6)


def test_acquire_by_the_holder_keeps_its_epoch_and_takes_a_new_ttl(witness, witness_state, clock):
    acquire(witness)
    clock.advance(1.0)

    answer = acquire(witness, ttl_s=8.0)

    assert (answer.status, answer.body["epoch"], answer.body["remaining_s"]) == (200, 5, 8.0)
    assert witness_state.load()["ttl_s"] == 8.0


def test_renew_extends_the_holder_lease_by_its_ttl(witness, clock):
    acquire(witness)
    clock.advance(4.0)

    answer = renew(witness, 5)

    assert (answer.status, answer.body["remaining_s"]) == (200, 5.0)


@pytest.mark.parametrize(
    ("holder", "epoch", "ttl_s", "wait", "match"),
    [
        pytest.param("router-b:1", 5, 5.0, 0.0, "not this holder", id="other-holder"),
        pytest.param("router-a:1", 4, 5.0, 0.0, "not this holder", id="old-epoch"),
        pytest.param("router-a:1", 5, 5.0, 5.0, "not this holder", id="expired"),
        pytest.param("router-a:1", 5, 6.0, 0.0, "ttl", id="other-ttl"),
    ],
)
def test_renew_refuses_anything_but_the_holder_unexpired_epoch(
    witness, clock, holder, epoch, ttl_s, wait, match
):
    acquire(witness)
    clock.advance(wait)

    answer = renew(witness, epoch, holder=holder, ttl_s=ttl_s)

    assert answer.status == 409
    assert match in answer.body["error"]


def test_release_frees_the_lease_at_once(witness, witness_state):
    acquire(witness, holder="router-a:1")

    released = release(witness, 5)
    taken = acquire(witness, holder="router-b:1")

    assert released.status == 200
    assert (taken.status, taken.body["epoch"]) == (200, 6)
    assert witness_state.load()["holder"] == "router-b:1"


@pytest.mark.parametrize(
    ("holder", "epoch"), [("router-b:1", 5), ("router-a:1", 4)], ids=["other-holder", "old-epoch"]
)
def test_release_refuses_anything_but_the_holder_epoch(witness, holder, epoch):
    acquire(witness, holder="router-a:1")

    answer = release(witness, epoch, holder=holder)

    assert answer.status == 409
    assert witness.read().body["holder"] == "router-a:1"


@pytest.mark.parametrize(
    ("operation", "body", "match"),
    [
        pytest.param("acquire", {"holder": "", "ttl_s": 5}, "holder", id="empty-holder"),
        pytest.param("acquire", {"holder": "a" * 257, "ttl_s": 5}, "holder", id="long-holder"),
        pytest.param("acquire", {"holder": "a", "ttl_s": True}, "ttl_s", id="boolean-ttl"),
        pytest.param("acquire", {"holder": "a", "ttl_s": 31}, "ttl_s", id="ttl-over-max"),
        pytest.param("acquire", {"holder": "a", "ttl_s": 0}, "ttl_s", id="zero-ttl"),
        pytest.param(
            "acquire", {"holder": "a", "ttl_s": 5, "after_epoch": -1}, "after_epoch", id="after"
        ),
        pytest.param("renew", {"holder": "a", "ttl_s": 5, "epoch": 0}, "epoch", id="renew-epoch"),
        pytest.param("release", {"epoch": 1}, "holder", id="release-without-holder"),
    ],
)
def test_an_invalid_lease_request_is_answered_400_naming_the_field(witness, operation, body, match):
    answer = witness.handle(operation, json.dumps(body))

    assert answer.status == 400
    assert match in answer.body["error"]
    assert witness.requests[(operation, "invalid")] == 1


@pytest.mark.parametrize("body", [b"[1]", b"\xff", b"{"], ids=["list", "binary", "torn"])
def test_a_body_that_is_no_json_object_is_answered_400(witness, body):
    assert witness.handle("renew", body).status == 400


def test_a_grant_whose_state_write_fails_answers_503_and_changes_nothing(
    make_witness, tmp_path, clock
):
    witness = make_witness(StateFile(tmp_path / "missing" / "lease.json"), max_ttl_s=MAX_TTL)
    clock.advance(MAX_TTL)

    answer = acquire(witness)

    assert answer.status == 503
    assert witness.read().body["epoch"] == 0
    assert witness.requests[("acquire", "error")] == 1


def test_a_restarted_witness_keeps_an_unreleased_lease_for_its_ttl(
    make_witness, witness, witness_state, clock
):
    acquire(witness, holder="router-a:1")
    clock.advance(4.0)
    restarted = make_witness()

    refused = acquire(restarted, holder="router-b:1")
    renewed = renew(restarted, 5)

    assert refused.status == 409
    assert (renewed.status, renewed.body["remaining_s"]) == (200, 5.0)


def test_a_restarted_witness_frees_a_released_lease_at_once(make_witness, witness, witness_state):
    acquire(witness, holder="router-a:1")
    release(witness, 5)

    answer = acquire(make_witness(), holder="router-b:1")

    assert (answer.status, answer.body["epoch"]) == (200, 6)


@pytest.mark.parametrize(
    ("content", "match"),
    [
        pytest.param("{", "cannot read", id="torn"),
        pytest.param('{"schema": "other", "schema_version": 1}', "schema", id="other-schema"),
        pytest.param({"epoch": -1}, "epoch", id="negative-epoch"),
        pytest.param({"holder": 7}, "holder", id="numeric-holder"),
        pytest.param({"ttl_s": -1}, "ttl_s", id="negative-ttl"),
        pytest.param({"released": "yes"}, "released", id="text-released"),
    ],
)
def test_state_file_refuses_a_document_it_cannot_trust(witness_state, content, match):
    witness_state.path.parent.mkdir()
    if isinstance(content, dict):
        record = {"epoch": 1, "holder": "a", "ttl_s": 5.0, "released": False, **content}
        content = json.dumps({"schema": "narwhal.witness-lease", "schema_version": 1, **record})
    witness_state.path.write_text(content)

    with pytest.raises(StateError, match=match):
        witness_state.load()


def test_witness_refuses_a_max_ttl_that_is_not_positive(witness_state):
    with pytest.raises(ValueError, match="max ttl"):
        Witness(witness_state, max_ttl_s=0.0)


def metric_samples(witness) -> dict[str, float]:
    """Sample values by metric and labels."""
    found = [sample for family in witness.metrics() for sample in family.samples]
    return {"/".join([s.name, *s.labels.values()]): s.value for s in found}


def test_metrics_report_the_lease_holder_and_request_outcomes(witness, clock):
    acquire(witness, holder="router-a:1")
    acquire(witness, holder="router-b:1")
    clock.advance(2.0)

    samples = metric_samples(witness)

    assert samples["narwhal_witness_lease_epoch"] == 5
    assert samples["narwhal_witness_lease_held"] == 1
    assert samples["narwhal_witness_lease_remaining_seconds"] == 3.0
    assert samples["narwhal_witness_lease_holder/router-a"] == 1
    key = "narwhal_witness_requests_total/acquire/%s"
    assert (samples[key % "granted"], samples[key % "refused"]) == (1, 1)


def test_metrics_report_no_holder_once_the_lease_expired(witness, clock):
    acquire(witness)
    clock.advance(6.0)

    samples = metric_samples(witness)

    assert samples["narwhal_witness_lease_held"] == 0
    assert samples["narwhal_witness_lease_remaining_seconds"] == 0
    assert not any(name.startswith("narwhal_witness_lease_holder") for name in samples)


def test_the_server_exports_the_families_of_the_witness(witness, token, metric_series):
    acquire(witness, holder="router-a:1")
    server = WitnessServer(("127.0.0.1", 0), witness, token)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.request("GET", "/metrics")
        text = connection.getresponse().read().decode()
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    found, expected = metric_series("witness", text)

    assert found == expected
    assert all(family["series"] for family in found.values())


def test_respond_signs_the_answer_to_the_request_nonce(witness, token, wall):
    gate = Gate(token, wall_clock=wall)
    headers = signed_headers(token, "GET", "/lease", b"", at=wall.now)

    status, payload, signature = respond(witness, gate, "GET", "/lease", headers, b"")

    assert status == 200
    assert json.loads(payload)["epoch"] == 4
    expected = answer_signature(token, status, payload, headers[NONCE_HEADER])
    assert signature == {SIGNATURE_HEADER: expected}


def test_respond_refuses_an_unsigned_request_with_a_signed_401(witness, token, wall):
    gate = Gate(token, wall_clock=wall)

    status, _, _ = respond(witness, gate, "POST", "/lease/acquire", {}, b"{}")

    assert status == 401
    assert witness.requests[("acquire", "unauthenticated")] == 1


def test_respond_tells_a_request_signed_before_the_start_when_the_witness_started(
    witness, token, wall
):
    gate = Gate(token, wall_clock=wall)
    body = b"{}"
    headers = signed_headers(token, "POST", "/lease/renew", body, at=wall.now - 1.0)

    status, payload, _ = respond(witness, gate, "POST", "/lease/renew", headers, body)

    answer = json.loads(payload)
    assert status == 401
    assert (answer["error"], answer[STARTED_FIELD]) == (STARTED_REFUSAL, wall.now)


def test_main_exits_2_without_a_valid_control_token(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(ROUTER_TOKEN_ENV, "short")

    status = main(["--state", str(tmp_path / "lease.json")])

    assert status == 2
    assert ROUTER_TOKEN_ENV in capsys.readouterr().err


def test_main_exits_2_with_a_state_file_it_cannot_read(tmp_path, monkeypatch, token, capsys):
    monkeypatch.setenv(ROUTER_TOKEN_ENV, token)
    state = tmp_path / "lease.json"
    state.write_text("{")

    status = main(["--state", str(state)])

    assert status == 2
    assert str(state) in capsys.readouterr().err


def test_main_exits_1_when_it_cannot_bind_its_address(tmp_path, monkeypatch, token, capsys):
    monkeypatch.setenv(ROUTER_TOKEN_ENV, token)
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        port = taken.getsockname()[1]

        status = main(["--state", str(tmp_path / "w" / "lease.json"), "--port", str(port)])

    assert status == 1
    assert f"bind 127.0.0.1:{port}" in capsys.readouterr().err
    assert (tmp_path / "w").stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    ("option", "match"),
    [(["--port", "70000"], "--port"), (["--max-ttl", "nan"], "--max-ttl")],
    ids=["port", "max-ttl"],
)
def test_main_rejects_an_option_out_of_range(tmp_path, capsys, option, match):
    with pytest.raises(SystemExit) as stopped:
        main(["--state", str(tmp_path / "lease.json"), *option])

    assert stopped.value.code == 2
    assert match in capsys.readouterr().err
