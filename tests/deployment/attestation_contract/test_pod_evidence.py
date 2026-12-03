"""Tests for the pod evidence document and its fetch from the sidecar."""

from __future__ import annotations

import base64
import itertools
import json

import httpx
import pytest

from narwhal.deployment.attestation_contract import capture, pod_evidence

from .conftest import CID

URL = "http://10.1.0.7:8010/v1/pod-evidence"
RECORDS = {"checkpoint.json": b'{"tree": 1}', "runtime-check.json": b'{"ok": true}'}


def published(pod, container_id=CID):
    """Publish an attempt for an engine container in the pod evidence."""
    home = pod / "containers" / container_id
    attempt = capture.new_attempt(home)
    (attempt / "engine-attestation.json").write_text("{}")
    (attempt / "pod-identity.json").write_text("{}")
    capture.publish(home, attempt)
    return attempt


@pytest.fixture
def pod(tmp_path):
    """Pod evidence directory with the checkpoint and runtime-check records."""
    root = tmp_path / "pod-evidence"
    root.mkdir()
    for name, data in RECORDS.items():
        (root / name).write_bytes(data)
    return root


def test_document_serves_the_records_and_each_published_attempt(pod):
    attempt = published(pod)
    (pod / "containers/other").mkdir()
    (pod / "containers/other/capture-refused.json").write_text('{"error": "leak"}')
    (pod / "containers/link").symlink_to(pod / "containers" / CID)

    found = pod_evidence.files(pod_evidence.document(pod))

    base = f"containers/{CID}"
    assert set(found) == {
        *RECORDS,
        f"{base}/{capture.PUBLISHED}",
        f"{base}/attestation/{attempt.name}/engine-attestation.json",
        f"{base}/attestation/{attempt.name}/pod-identity.json",
        f"containers/other/{capture.REFUSED}",
    }
    assert found["checkpoint.json"] == RECORDS["checkpoint.json"]


@pytest.mark.parametrize(
    ("answer", "named"),
    [
        pytest.param([], "no narwhal.pod-evidence document", id="list"),
        pytest.param(
            {"schema": "other", "schema_version": 1, "files": {}}, "no narwhal", id="schema"
        ),
        pytest.param({"files": {"../x": ""}}, "unsafe file '../x'", id="climbing"),
        pytest.param({"files": {"/etc/x": ""}}, "unsafe file", id="absolute"),
        pytest.param({"files": {"a": 1}}, "unsafe file 'a'", id="not-text"),
        pytest.param({"files": {"a": "!!"}}, "holds a in an unreadable form", id="base64"),
    ],
)
def test_files_refuses_a_malformed_answer(answer, named):
    if isinstance(answer, dict) and "schema" not in answer:
        answer = {"schema": pod_evidence.SCHEMA, "schema_version": 1, **answer}

    with pytest.raises(ValueError, match=named):
        pod_evidence.files(answer)


@pytest.mark.parametrize(
    ("expected", "sent", "allowed"),
    [
        (None, None, True),
        ({"authorization": "Bearer k"}, "Bearer k", True),
        ({"Authorization": "Bearer k"}, "Bearer x", False),
        ({"Authorization": "Bearer k"}, None, False),
    ],
    ids=["keyless-engine", "key", "wrong-key", "no-key"],
)
def test_authorized_needs_the_engine_key_when_the_engine_has_one(expected, sent, allowed):
    assert pod_evidence.authorized(expected, sent) is allowed


def test_evidence_url_sits_beside_the_attestation_route():
    assert pod_evidence.evidence_url("http://10.1.0.7:8010/v1/attestation?x=1") == URL


def test_published_ready_reports_a_refusal_and_a_publication(pod):
    ready = pod_evidence.published_ready(CID)
    before = ready(pod)
    (pod / "containers/refused").mkdir(parents=True)
    (pod / "containers/refused/capture-refused.json").write_text('{"error": "leak"}')
    published(pod)

    assert (before, ready(pod)) == (None, "")
    assert pod_evidence.published_ready("refused")(pod) == "leak"


def answering(*answers: httpx.Response | Exception) -> httpx.Client:
    """HTTP client that gives the listed answers in turn and repeats the last one."""
    replies = itertools.chain(answers, itertools.repeat(answers[-1]))

    def handle(request: httpx.Request) -> httpx.Response:
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    return httpx.Client(transport=httpx.MockTransport(handle))


def evidence_answer(files: dict[str, bytes]) -> httpx.Response:
    """Response that carries files as a pod evidence document."""
    encoded = {name: base64.b64encode(data).decode() for name, data in files.items()}
    return httpx.Response(
        200, json={"schema": pod_evidence.SCHEMA, "schema_version": 1, "files": encoded}
    )


class Clock:
    """Fake clock advanced by its own sleep."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        """Current time."""
        return self.now

    def sleep(self, seconds: float) -> None:
        """Move the clock forward."""
        self.now += seconds


def test_fetch_asks_until_the_sidecar_serves_the_records(tmp_path):
    client = answering(
        httpx.Response(503, text="starting"),
        httpx.ConnectError("refused"),
        evidence_answer({"checkpoint.json": b"{}"}),
        evidence_answer(RECORDS),
    )
    clock, into = Clock(), tmp_path / "copy"

    pod_evidence.fetch(
        URL,
        into,
        pod_evidence.records_ready,
        headers=None,
        seconds=60,
        client=client,
        clock=clock,
        sleep=clock.sleep,
    )

    assert (into / "runtime-check.json").read_bytes() == RECORDS["runtime-check.json"]
    assert clock.now == 3 * pod_evidence.FETCH_POLL_S


def test_fetch_raises_the_reason_the_sidecar_refused_with(tmp_path):
    refusal = {
        f"containers/{CID}/{capture.REFUSED}": json.dumps({"error": "holds the key"}).encode()
    }
    clock = Clock()

    with pytest.raises(ValueError, match="holds the key"):
        pod_evidence.fetch(
            URL,
            tmp_path / "copy",
            pod_evidence.published_ready(CID),
            headers={},
            seconds=60,
            client=answering(evidence_answer(refusal)),
            clock=clock,
            sleep=clock.sleep,
        )


def test_fetch_gives_up_after_the_deadline_with_the_last_answer(tmp_path):
    clock = Clock()

    with pytest.raises(ValueError, match=r"in 5s.*HTTP 401: send the key"):
        pod_evidence.fetch(
            URL,
            tmp_path / "copy",
            pod_evidence.records_ready,
            headers={},
            seconds=5,
            client=answering(httpx.Response(401, text="send the key")),
            clock=clock,
            sleep=clock.sleep,
        )
