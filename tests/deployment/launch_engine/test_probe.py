"""Test the live HTTP probe of a started engine."""

from __future__ import annotations

import json

import httpx
import pytest

from narwhal.deployment.launch_engine.cli import main
from narwhal.deployment.launch_engine.evidence import CheckFailed
from narwhal.deployment.launch_engine.plan import load
from narwhal.deployment.launch_engine.probe import RECORD, SCHEMA, probe, summary
from narwhal.files import digest

from .conftest import ENGINE_VERSION, IMAGE_ID, write_checked

CID = "c" * 64
STARTED_AT = "2026-01-01T00:00:00Z"
# STARTED_AT in seconds since the epoch.
STARTED_S = 1767225600.0


@pytest.fixture
def started_run(prepared, fp):
    """Prepare a checked launch with a running container."""
    run = prepared()
    write_checked(run)
    (run / "container.id").write_text(CID + "\n")
    (run / "container-start.json").write_text(
        json.dumps({"container_id": CID, "started_at": STARTED_AT})
    )
    state = {"Running": True, "StartedAt": STARTED_AT}
    fp.register(
        ["docker", "inspect", "--format", "{{json .}}", CID],
        stdout=json.dumps({"Id": CID, "Image": IMAGE_ID, "State": state}),
    )
    return run


def engine(**overrides):
    """Serve vLLM engine routes, with per-route overrides."""
    routes = {
        "/health": httpx.Response(200, text=""),
        "/version": httpx.Response(200, json={"version": ENGINE_VERSION}),
        "/v1/models": httpx.Response(200, json={"data": [{"id": "test-model"}]}),
        "/metrics": httpx.Response(200, text=f"process_start_time_seconds {STARTED_S + 0.5}\n"),
        "/v1/completions": httpx.Response(200, json={"choices": [{"text": " blue"}]}),
        **overrides,
    }
    return httpx.MockTransport(lambda request: routes[request.url.path])


def test_probe_records_each_response_and_the_passing_checks(started_run, tmp_path):
    out = tmp_path / "probe"

    record = probe(started_run, load(started_run), out, transport=engine())

    assert record == json.loads((out / RECORD).read_text())
    assert (record["schema"], record["role"], record["container_id"]) == (SCHEMA, "engine-1", CID)
    assert record["plan_sha256"] == digest(started_run / "launch.json")
    assert record["process_start_time_seconds"] == STARTED_S + 0.5
    assert record["responses"]["completion.json"] == digest(out / "completion.json")
    assert sorted(record["responses"]) == [
        "completion.json",
        "health.txt",
        "metrics.txt",
        "models.json",
        "version.json",
    ]
    assert summary(record) == (
        "engine-1: engine health, version, model, process start and completion passed."
    )


@pytest.mark.parametrize(
    ("route", "response", "cause"),
    [
        ("/health", httpx.Response(503), "/health returned HTTP 503"),
        ("/version", httpx.Response(500), "/version returned HTTP 500"),
        ("/version", httpx.Response(200, json={"version": "0.10.0"}), "'0.10.0'"),
        ("/v1/models", httpx.Response(200, text="<html>"), "no JSON document"),
        ("/v1/models", httpx.Response(200, json={"data": [{"id": "other"}]}), "'other'"),
        (
            "/metrics",
            httpx.Response(200, text=f"process_start_time_seconds {STARTED_S + 60}\n"),
            "not the container start",
        ),
        ("/metrics", httpx.Response(200, text="up 1\n"), "process_start_time_seconds"),
        ("/v1/completions", httpx.Response(200, json={"choices": []}), "no completion text"),
    ],
    ids=[
        "health",
        "version-status",
        "version",
        "models-json",
        "model",
        "process-start",
        "no-start",
        "completion",
    ],
)
def test_probe_fails_a_check_the_engine_does_not_pass(
    started_run, tmp_path, route, response, cause
):
    with pytest.raises(CheckFailed, match=cause):
        probe(
            started_run,
            load(started_run),
            tmp_path / "probe",
            transport=engine(**{route: response}),
        )

    assert not (tmp_path / "probe" / RECORD).exists()


def test_probe_refuses_an_evidence_directory_with_earlier_evidence(started_run, tmp_path):
    (tmp_path / "probe").mkdir()
    (tmp_path / "probe/health.txt").write_text("")

    with pytest.raises(FileExistsError):
        probe(started_run, load(started_run), tmp_path / "probe", transport=engine())


def test_probe_fails_when_the_recorded_container_is_not_serving(prepared, tmp_path):
    run = prepared()
    write_checked(run)

    with pytest.raises(CheckFailed, match="not serving"):
        probe(run, load(run), tmp_path / "probe", transport=engine())


def test_probe_refuses_a_kubernetes_plan(prepared_kubernetes, tmp_path):
    run = prepared_kubernetes()

    with pytest.raises(ValueError, match="Kubernetes"):
        probe(run, load(run), tmp_path / "probe")


def test_the_probe_command_reports_a_failed_check_as_a_failed_gate(prepared, tmp_path, capsys):
    run = prepared()
    write_checked(run)
    capsys.readouterr()

    status = main(
        ["probe", "--run", str(run), "--out", str(tmp_path / "probe"), "--format", "json"]
    )

    result = json.loads(capsys.readouterr().out)
    assert (status, result["status"]) == (1, "failed_gate")
    assert result["errors"][0]["code"] == "gate_failed"


def test_the_probe_command_fails_with_status_1_in_text_output(prepared, tmp_path, capsys):
    run = prepared()
    write_checked(run)

    with pytest.raises(SystemExit) as exit_:
        main(["probe", "--run", str(run), "--out", str(tmp_path / "probe")])

    assert exit_.value.code == 1
    assert "not serving" in capsys.readouterr().err


def test_the_probe_command_fails_with_status_2_for_a_run_it_cannot_load(tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_:
        main(["probe", "--run", str(tmp_path / "missing"), "--out", str(tmp_path / "probe")])

    assert exit_.value.code == 2
    assert "load run" in capsys.readouterr().err


def test_the_probe_command_refuses_earlier_evidence(started_run, tmp_path, capsys):
    run = started_run
    (tmp_path / "probe").mkdir()
    (tmp_path / "probe/probe.json").write_text("{}")

    with pytest.raises(SystemExit) as exit_:
        main(["probe", "--run", str(run), "--out", str(tmp_path / "probe")])

    assert exit_.value.code == 1
    assert "evidence already exists" in capsys.readouterr().err
