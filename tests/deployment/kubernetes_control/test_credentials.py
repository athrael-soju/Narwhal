"""Tests for the key check and the recorded credential HMACs."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment.kubernetes import jobs
from narwhal.deployment.kubernetes.target.credentials import CREDENTIAL_FILE
from narwhal.deployment.pipeline.runner.contract import StageFailed
from narwhal.runtime.kubernetes_api import JOB

from .conftest import KEY_REPORT, key_check


def test_a_run_keeps_the_salt_and_hmacs_of_the_key_check(accessed, api):
    recorded = accessed.credentials.recorded_credential()

    assert recorded["hmac"] == KEY_REPORT["hmac_sha256"]
    assert recorded["control_hmac"] == KEY_REPORT["control_hmac_sha256"]
    assert len(recorded["salt"]) == 64
    assert accessed.credentials.key_hmacs(observe=False) == {
        "hmac_sha256": KEY_REPORT["hmac_sha256"],
        "control_hmac_sha256": KEY_REPORT["control_hmac_sha256"],
    }
    assert api.list(JOB).items == []


@pytest.mark.parametrize(
    ("report", "named"),
    [
        pytest.param({"hmac_sha256": "e" * 64}, "router control token", id="no-control-hmac"),
        pytest.param({**KEY_REPORT, "hmac_sha256": "short"}, "engine API key", id="bad-key-hmac"),
        pytest.param(
            {k: v for k, v in KEY_REPORT.items() if k != "engine_key_weak"},
            "check of the engine API key",
            id="no-check",
        ),
    ],
)
def test_a_key_check_without_its_report_fails(
    deployment, api, live_fleet, stage_inputs, report, named
):
    api.run_job = key_check(report)

    with pytest.raises(jobs.GateOutputError, match=named):
        deployment.runner().run(stage_inputs, until="access")


def test_a_run_for_a_fleet_the_namespace_lost_runs_no_key_check(deployment, api, stage_inputs):
    with pytest.raises(StageFailed, match="NarwhalFleet"):
        deployment.runner().run(stage_inputs, until="access")

    assert ("create", "Job") not in [write[:2] for write in api.writes]


def test_recorded_credential_refuses_a_file_without_a_salt(deployment):
    (deployment.directory / CREDENTIAL_FILE).write_text(json.dumps({"hmac": "e" * 64}))

    with pytest.raises(ValueError, match=CREDENTIAL_FILE):
        deployment.credentials.recorded_credential()
