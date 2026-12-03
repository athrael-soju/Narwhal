"""Test the run record fields, keyed digests and the run lock."""

from __future__ import annotations

import copy
import json
import os
import stat
from typing import Any

import pytest

from narwhal.contracts import ContractVersionError
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.pipeline.run_record import RunLocked

KEYED = "hmac-sha256:" + "1" * 64
DIGEST = "sha256:" + "2" * 64


def stage_entry() -> dict[str, Any]:
    """Build the passed record of the `fetch` stage."""
    return {
        "stage": "fetch",
        "scope": "W",
        "instance": "",
        "status": "passed",
        "attempt": 1,
        "directory": "stages/fetch/attempt-1",
        "definition": DIGEST,
        "input_digests": {"config": KEYED, "plan[h1]": DIGEST},
        "outputs": [
            {
                "path": "stages/fetch/attempt-1/a.txt",
                "hmac_sha256": KEYED,
                "size": 1,
                "mode": "0600",
            }
        ],
        "live_outputs": [],
        "products": {"plan": "v1"},
        "processes": [],
        "command": None,
        "started_at": 1.0,
        "ended_at": 2.0,
        "failure": None,
        "invalidation": None,
        "jobs": [],
        "job_uids": {},
        "stale_jobs": [],
        "reasons": ["no attempt yet"],
        "observed_at": {},
        "reused": None,
    }


@pytest.fixture
def body() -> dict[str, Any]:
    """Build a valid run record with one stage."""
    return {
        "run_id": "a" * 32,
        "target": "ssh",
        "narwhal_version": "1.0.0",
        "revision": "rev-1",
        "graph_sha256": DIGEST,
        "created_at": 1.0,
        "updated_at": 2.0,
        "lock": None,
        "stale_locks": [],
        "inputs": {"config": {"digest": KEYED, "source": "fleet.yaml"}},
        "until": None,
        "stages": {"fetch": stage_entry()},
    }


def set_dotted(document: dict[str, Any], dotted: str, value: object) -> None:
    """Set the value at a dotted path such as `stages.fetch.attempt`."""
    *parents, name = dotted.split(".")
    node: Any = document
    for part in parents:
        node = node[part]
    node[name] = value


@pytest.mark.parametrize(
    ("stage", "instance", "expected"), [("fetch", "", "fetch"), ("start", "h1", "start[h1]")]
)
def test_key_names_a_stage_and_its_instance(stage, instance, expected):
    assert run_record.key(stage, instance) == expected


def test_write_then_read_returns_the_body_without_its_schema_fields(tmp_path, body):
    run_record.write(tmp_path, body)

    assert run_record.read(tmp_path) == body


def test_write_keeps_the_record_private_and_versioned(tmp_path, body):
    run_record.write(tmp_path, body)
    path = tmp_path / run_record.RECORD

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text())["schema"] == "narwhal.deployment-run"


def test_write_keys_digests_an_earlier_runner_left_unkeyed(tmp_path, body):
    body["inputs"]["config"]["digest"] = DIGEST
    entry = body["stages"]["fetch"]
    entry["input_digests"]["config"] = DIGEST
    entry["outputs"] = [
        {"path": "stages/fetch/attempt-1/a.txt", "sha256": "3" * 64, "size": 1, "mode": "0600"}
    ]

    run_record.write(tmp_path, body)
    found = run_record.read(tmp_path)

    salt = run_record.find_salt(tmp_path)
    assert salt is not None
    assert found["inputs"]["config"]["digest"] == run_record.keyed(salt, DIGEST)
    assert found["stages"]["fetch"]["input_digests"] == {
        "config": run_record.keyed(salt, DIGEST),
        "plan[h1]": DIGEST,
    }
    assert found["stages"]["fetch"]["outputs"][0]["hmac_sha256"] == run_record.keyed(
        salt, "sha256:" + "3" * 64
    )


def test_salt_is_made_once_and_kept(tmp_path):
    assert run_record.find_salt(tmp_path) is None

    made = run_record.salt(tmp_path)

    assert len(made) == 32
    assert run_record.salt(tmp_path) == made == run_record.find_salt(tmp_path)


def test_read_refuses_a_record_of_an_earlier_version(tmp_path, body):
    (tmp_path / run_record.RECORD).write_text(
        json.dumps({"schema": "narwhal.deployment-run", "schema_version": 1, **body})
    )

    with pytest.raises(ContractVersionError, match="version 1 run record"):
        run_record.read(tmp_path)


def test_read_refuses_malformed_json(tmp_path):
    (tmp_path / run_record.RECORD).write_text("{")

    with pytest.raises(ContractVersionError, match="malformed JSON"):
        run_record.read(tmp_path)


@pytest.mark.parametrize(
    ("dotted", "value", "match"),
    [
        ("run_id", "xyz", "run_id"),
        ("target", "local", "target must be one of"),
        ("revision", " ", "revision"),
        ("graph_sha256", "abc", "graph_sha256"),
        ("created_at", True, "created_at"),
        ("lock", {"owner": {}}, "lock must be"),
        ("stale_locks", [{}], "stale_locks"),
        ("inputs.config.digest", DIGEST, "inputs.config"),
        ("until", "", "until"),
        ("stages.fetch.extra", 1, "stages.fetch fields"),
        ("stages.fetch.instance", "-h1", "stages.fetch.instance"),
        ("stages.fetch.stage", "start", "key names another instance"),
        ("stages.fetch.status", "done", "status must be one of"),
        ("stages.fetch.attempt", 0, "attempt must be a positive integer"),
        ("stages.fetch.directory", "../out", "directory must be a run-relative path"),
        ("stages.fetch.directory", "/out", "directory must be a run-relative path"),
        ("stages.fetch.definition", "abc", "definition"),
        ("stages.fetch.input_digests", {"config": DIGEST}, "input_digests"),
        ("stages.fetch.outputs", [{"path": "a"}], "outputs needs"),
        ("stages.fetch.live_outputs", ["/abs"], "live_outputs"),
        ("stages.fetch.products", [], "products"),
        ("stages.fetch.processes", ["pid"], "processes"),
        ("stages.fetch.command", {"argv": ["a"]}, "command"),
        ("stages.fetch.ended_at", None, "only a running stage has no end"),
        (
            "stages.fetch.failure",
            {"message": "m", "recovery": "r", "context": {}},
            "records its failure",
        ),
        ("stages.fetch.status", "failed", "records its failure"),
        ("stages.fetch.jobs", ["Bad_Name"], "jobs must list distinct Job names"),
        ("stages.fetch.stale_jobs", ["job", "job"], "stale_jobs must list distinct"),
        ("stages.fetch.job_uids", {"job": "uid-1"}, "job_uids"),
        ("stages.fetch.reasons", [" "], "reasons"),
        ("stages.fetch.observed_at", {"other": 1.0}, "observed_at"),
        ("stages.fetch.status", "invalidated", "an invalidated stage, and only it"),
        ("stages.fetch.reused", {"run_id": "x"}, "reused"),
    ],
)
def test_validate_refuses_a_record_that_breaks_the_contract(tmp_path, body, dotted, value, match):
    set_dotted(body, dotted, value)

    with pytest.raises(ContractVersionError, match=match):
        run_record.validate(body, tmp_path / run_record.RECORD)


def test_validate_accepts_a_reused_stage(tmp_path, body):
    body["stages"]["fetch"]["reused"] = {
        "run_id": "b" * 32,
        "run": "/runs/first",
        "attempt": 2,
        "measured_at": 1.0,
        "digests": {"config": KEYED},
    }

    run_record.validate(body, tmp_path / run_record.RECORD)


def test_locked_refuses_a_second_holder_that_has_not_recorded_its_owner(tmp_path):
    with (
        run_record.locked(tmp_path),
        pytest.raises(RunLocked, match="not recorded its owner"),
        run_record.locked(tmp_path),
    ):
        pass


def test_locked_refusal_names_a_live_recorded_owner(tmp_path, body):
    body["lock"] = {"owner": run_record.owner(), "acquired_at": 1.0}
    run_record.write(tmp_path, body)

    with (
        run_record.locked(tmp_path),
        pytest.raises(RunLocked, match=f"pid {os.getpid()}") as found,
        run_record.locked(tmp_path),
    ):
        pass
    assert found.value.owner == body["lock"]["owner"]


def test_locked_is_free_again_after_its_holder_leaves(tmp_path):
    with run_record.locked(tmp_path):
        pass

    with run_record.locked(tmp_path):
        pass


@pytest.mark.parametrize(
    ("field", "value", "running"),
    [
        (None, None, True),
        ("hostname", "elsewhere", False),
        ("boot_id", "another-boot", False),
        ("start_ticks", -1, False),
        ("pid", 2**22 + 1, False),
    ],
)
def test_owner_running_matches_host_boot_and_process_start(field, value, running):
    owner = copy.deepcopy(run_record.owner())
    if field is not None:
        owner[field] = value

    assert run_record.owner_running(owner) is running
