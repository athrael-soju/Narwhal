"""Tests for export requests, the export script and Job, and fleet requests and answers."""

from __future__ import annotations

import json
import math
import random

import pytest

from narwhal.deployment.kubernetes import export, fleet, jobs

from .conftest import NARWHAL_IMAGE, export_log

NONCE = "0123456789abcdef0123456789abcdef"


def test_export_request_parses_the_value_it_writes():
    request = export.Request(NONCE, {"stages/discover": [2, 1, 2]}, "stages/discover/attempt-1/a")

    parsed = export.Request.parse(request.value())

    assert parsed == export.Request(NONCE, {"stages/discover": (1, 2)}, request.after)


@pytest.mark.parametrize(
    ("text", "cause"),
    [
        ("{", "not JSON"),
        (json.dumps({"nonce": NONCE, "extra": 1}), "only nonce, held and after"),
        (json.dumps({"nonce": "ABC"}), "nonce"),
        (json.dumps({"nonce": NONCE, "held": {"runs/x": [1]}}), "held"),
        (json.dumps({"nonce": NONCE, "held": {"stages/discover": [0]}}), "held"),
        (json.dumps({"nonce": NONCE, "after": "../run.salt"}), "after"),
        ("x" * (64 * 1024 + 1), "at most"),
    ],
    ids=["json", "field", "nonce", "held-path", "held-number", "after", "size"],
)
def test_export_request_parse_refuses_a_request_no_export_runs(text, cause):
    with pytest.raises(ValueError, match=cause):
        export.Request.parse(text)


def test_export_request_refuses_more_attempts_than_an_annotation_holds():
    held = {f"stages/s{n}": list(range(1, 50)) for n in range(1000)}

    with pytest.raises(ValueError, match="new run directory"):
        export.Request(NONCE, held).value()


@pytest.mark.parametrize(
    ("name", "safe"),
    [
        ("stages/discover/attempt-1/report.json", True),
        ("run.json", True),
        ("stages//x", False),
        ("stages/../run.salt", False),
        ("/etc/passwd", False),
        ("a b", False),
        ("a" * 1025, False),
    ],
)
def test_safe_path_accepts_only_plain_relative_names(name, safe):
    assert export.safe_path(name) is safe


RECORD = {
    "stages": {
        "discover": {"directory": "stages/discover/attempt-2", "status": "passed"},
        "engine-check:engine-1": {
            "directory": "stages/engine-check/engine-1/attempt-3",
            "status": "running",
        },
        "odd": {"directory": "elsewhere/attempt-1", "status": "passed"},
    }
}


def test_finished_attempts_lists_every_attempt_that_will_not_change():
    assert export.finished_attempts(RECORD) == [
        ("stages/discover", 1),
        ("stages/discover", 2),
        ("stages/engine-check/engine-1", 1),
        ("stages/engine-check/engine-1", 2),
    ]


def test_wanted_lists_the_attempts_the_workstation_lacks_and_skips_links(tmp_path):
    for attempt in ("discover/attempt-1", "discover/attempt-2", "engine-check/engine-1/attempt-2"):
        (tmp_path / "stages" / attempt).mkdir(parents=True)
    (tmp_path / "stages/engine-check/engine-1/attempt-1").symlink_to(tmp_path / "stages")
    request = export.Request(NONCE, {"stages/discover": (1,)})

    assert export.wanted(RECORD, request, tmp_path) == [
        "stages/discover/attempt-2",
        "stages/engine-check/engine-1/attempt-2",
    ]


def test_export_program_returns_the_record_and_each_attempt_file(tmp_path):
    (tmp_path / "run.json").write_text("{}")
    attempt = tmp_path / "stages/discover/attempt-1"
    attempt.mkdir(parents=True)
    (attempt / "report.json").write_text("[]")
    (attempt / ".report.json.1").write_text("partial")

    output = export_log(tmp_path, ["stages/discover/attempt-1"])

    assert jobs.gate_files(output) == {
        "run.json": b"{}",
        "stages/discover/attempt-1/report.json": b"[]",
    }
    summary = json.loads(output.split(export.SUMMARY)[1].splitlines()[0])
    assert (summary["more"], summary["complete"]) == (False, ["stages/discover/attempt-1"])


def test_export_program_defers_what_does_not_fit_and_names_what_never_fits(tmp_path):
    attempt = tmp_path / "stages/profile/attempt-1"
    attempt.mkdir(parents=True)
    noise = random.Random(0)
    for name in ("a.json", "b.json"):
        (attempt / name).write_bytes(noise.randbytes(1024))
    (attempt / "0-huge.bin").write_bytes(noise.randbytes(4096))
    budget = export.EXPORT_RESERVE + 3000

    output = export_log(tmp_path, ["stages/profile/attempt-1"], budget=budget)

    summary = json.loads(output.split(export.SUMMARY)[1].splitlines()[0])
    assert set(jobs.gate_files(output)) == {"stages/profile/attempt-1/a.json"}
    assert summary["large"] == ["stages/profile/attempt-1/0-huge.bin"]
    assert (summary["more"], summary["complete"]) == (True, [])
    assert summary["last"] == "stages/profile/attempt-1/a.json"
    resumed = export_log(tmp_path, ["stages/profile/attempt-1"], summary["last"], budget)
    assert set(jobs.gate_files(resumed)) == {"stages/profile/attempt-1/b.json"}


def test_export_job_mounts_the_record_and_each_attempt_read_only(owner):
    attempts = [f"stages/s/attempt-{n}" for n in range(1, 67)]

    document = export.job(
        owner,
        export.Request(NONCE),
        attempts,
        image=NARWHAL_IMAGE,
        user=10001,
        group=10001,
        claim="narwhal-state",
        runs="runs/narwhal/uid",
    )

    spec = document["spec"]["template"]["spec"]
    mounts = spec["containers"][0]["volumeMounts"]
    env = {item["name"]: item["value"] for item in spec["containers"][0]["env"]}
    assert document["metadata"]["name"] == export.job_name(owner.uid, NONCE)
    assert document["metadata"]["ownerReferences"][0]["controller"] is False
    assert mounts[0]["subPath"] == "runs/narwhal/uid/run.json"
    assert len(mounts) == 1 + 64
    assert all(mount["readOnly"] for mount in mounts)
    assert env["NARWHAL_EXPORT_CAPPED"] == "1"
    assert spec["volumes"][0]["persistentVolumeClaim"]["readOnly"] is True
    assert spec["automountServiceAccountToken"] is False


@pytest.mark.parametrize(
    ("answer", "flying"),
    [({"job": "export-1"}, True), ({"job": "export-1", "sha256": "x"}, False), ({}, False)],
    ids=["running", "answered", "no-job"],
)
def test_export_in_flight_names_a_job_whose_pod_has_not_ended(answer, flying):
    assert export.in_flight(answer) is flying


def test_export_kept_drops_the_oldest_answers_and_keeps_one_in_flight():
    answers = [{"job": "flying"}, *({"nonce": str(n), "error": "x"} for n in range(5))]

    kept, dropped = export.kept(answers)

    assert [a.get("nonce") for a in kept] == [None, "2", "3", "4"]
    assert [a["nonce"] for a in dropped] == ["0", "1"]


@pytest.mark.parametrize(
    ("job", "done"),
    [
        ({"status": {"conditions": [{"type": "Failed", "status": "True"}]}}, True),
        ({"status": {"conditions": [{"type": "Complete", "status": "False"}]}}, False),
    ],
    ids=["failed", "running"],
)
def test_export_finished_reads_the_job_conditions(job, done):
    assert export.finished(job) is done


def test_fleet_request_parses_the_value_it_writes():
    request = fleet.Request(NONCE, "drain", ("n2",), 120.0)

    assert fleet.Request.parse(request.value()) == request


@pytest.mark.parametrize(
    ("verb", "engines", "deadline", "cause"),
    [
        ("restart", (), None, "verb must be one of"),
        ("drain", (), None, "drain names at least one engine"),
        ("status", ("n1",), None, "status names no engine"),
        ("readmit", ("n 1",), None, "engine IDs"),
        ("readmit", ("n1", "n1"), None, "each engine once"),
        ("readmit", ("n1",), 10.0, "drain only"),
        ("drain", ("n1",), 0.0, "positive seconds"),
        ("drain", ("n1",), math.inf, "positive seconds"),
    ],
    ids=[
        "verb",
        "drain-none",
        "status-engines",
        "engine-id",
        "repeat",
        "deadline-verb",
        "zero",
        "inf",
    ],
)
def test_fleet_request_refuses_a_request_the_router_cannot_run(verb, engines, deadline, cause):
    with pytest.raises(ValueError, match=cause):
        fleet.Request(NONCE, verb, engines, deadline)


@pytest.mark.parametrize(
    ("text", "cause"),
    [
        (None, "at most"),
        ("{", "not JSON"),
        (json.dumps({"nonce": NONCE, "verb": "status", "x": 1}), "only nonce"),
        (json.dumps({"nonce": NONCE, "verb": "drain", "engines": "n1"}), "list"),
        (
            json.dumps({"nonce": NONCE, "verb": "drain", "engines": ["n1"], "deadlineS": True}),
            "number",
        ),
        (json.dumps({"nonce": 5, "verb": "status"}), "nonce"),
    ],
    ids=["type", "json", "field", "engines", "deadline", "nonce"],
)
def test_fleet_request_parse_refuses_a_malformed_annotation(text, cause):
    with pytest.raises(ValueError, match=cause):
        fleet.Request.parse(text)


def test_fleet_answer_carries_the_result_or_says_it_is_too_large():
    request = fleet.Request(NONCE, "status")

    small = fleet.answer(request, {"outcome": "ok"}, "router-check-1")
    large = fleet.answer(request, {"rows": "x" * 40000}, "router-check-1")

    assert (small["outcome"], json.loads(small["result"])) == ("ok", {"outcome": "ok"})
    assert "result" not in large
    assert "action log" in large["error"]


def test_fleet_refused_cuts_the_message_and_keeps_only_a_known_verb():
    assert fleet.refused(NONCE, "drain", "x" * 2000) == {
        "nonce": NONCE,
        "error": "x" * 1024,
        "verb": "drain",
    }
    assert "verb" not in fleet.refused(NONCE, "explode", "no")


def test_fleet_kept_keeps_the_newest_answers_and_one_in_flight():
    answers = [{"nonce": "flying"}, *({"nonce": str(n), "result": "{}"} for n in range(5))]

    assert [a["nonce"] for a in fleet.kept(answers)] == ["flying", "2", "3", "4"]
