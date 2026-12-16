"""Tests for calibration evidence problems, calibration checks and the candidate deadline."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from narwhal.engines.builds import EngineBuilds
from narwhal.profiling.calibration import (
    CalibrationCheck,
    candidate_deadline,
    evidence_problems,
    verify_calibration,
)

from .conftest import COMPLETE_CONTRACT, calibration_document, fleet_config

DELETE = object()


def edit(document: dict[str, Any], path: tuple[Any, ...], value: Any) -> None:
    """Set, transform or delete the value at a path in a document."""
    *parents, last = path
    node = document
    for part in parents:
        node = node[part]
    if value is DELETE:
        del node[last]
    else:
        node[last] = value(node[last]) if callable(value) else value


@pytest.fixture
def cfg(tmp_path):
    """Fleet config with a calibration path."""
    return fleet_config(tmp_path, first_token_calibration_path=tmp_path / "calibration.json")


@pytest.fixture
def document(cfg, engines):
    """Complete calibration document of the fleet."""
    return calibration_document(cfg, engines)


def test_a_complete_calibration_has_no_problems(cfg, document):
    assert evidence_problems(cfg, document) == []


@pytest.mark.parametrize(
    ("path", "value", "problem"),
    [
        (("status",), "incomplete", "failed, expired, or insufficient"),
        (("changed_generations",), ["e0"], "changed_generations must be an empty list"),
        (("generation_errors",), DELETE, "generation_errors must be an empty list"),
        (("model",), "other", "model differs"),
        (("contract_fingerprint",), "abc", "engine contract differs"),
        (("engine_urls", "e1"), DELETE, "no samples for e1"),
        (("engine_urls", "e1"), "http://moved:8000", "addresses differ from the fleet for e1"),
        (("captured_at_unix",), 0, "no valid capture time"),
        (("process_starts", "e1"), DELETE, "lacks a process start"),
        (("duration_s",), True, "lacks its run duration"),
        (("samples_per_group",), 9, "at least 10 samples"),
        (("input_tokens",), [100, 100], "at least 10 samples"),
        (("attempts",), {}, "no group and raw-attempt records"),
        (("attempts", 0, "round"), DELETE, "attempts lack round records"),
        (("attempts", 0, "round"), 0, "attempts lack round records"),
        (("attempts", 0, "producer"), 3, "malformed raw attempts"),
        (("attempts", 0, "attempt"), 0, "invalid attempt index"),
        (("attempts", 0, "first_token_seconds"), -1.0, "invalid raw timing"),
        (("attempts", 0, "status"), "failed", "incomplete attempts"),
        (("groups", 0, "failed"), 1, "incomplete attempts"),
        (("groups", 0, "p99_seconds"), 9.0, "incorrect p99_seconds"),
        (("groups", 0, "candidate_deadline_s"), DELETE, "has no candidate deadline"),
        (("groups", 0), "row", "malformed group"),
        (("groups", 0, "producer"), DELETE, "malformed group key"),
        (("groups",), lambda rows: rows[1:], "raw attempts do not match its groups"),
        (("groups",), lambda rows: rows[1:], "does not cover every directed pair"),
        (("groups",), lambda rows: [*rows, rows[0]], "repeats a group"),
        (("candidate_deadline_s",), None, "no valid candidate deadline"),
        (("candidate_deadline_s",), 3.0, "raise engine.first_token_timeout_s"),
        (("candidate_deadline_s",), 0.9, "candidate differs from its measured groups"),
    ],
)
def test_evidence_problems_name_each_gap_in_the_calibration(cfg, document, path, value, problem):
    edit(document, path, value)
    problems = evidence_problems(cfg, document)
    assert any(problem in found for found in problems), problems


def test_evidence_problems_stop_at_an_unknown_schema(cfg, document):
    document["schema_version"] = 2
    assert evidence_problems(cfg, document) == [
        "first-token calibration has an unknown schema or version"
    ]


def test_evidence_problems_reject_a_group_for_an_engine_outside_the_set(cfg, document):
    del document["engine_urls"]["e1"]
    del document["process_starts"]["e1"]
    problems = evidence_problems(cfg, document, engines=cfg.engines[:1])
    assert any("group for an unrecorded engine" in found for found in problems)


def write(cfg, document) -> None:
    """Write the calibration file of the fleet."""
    cfg.first_token_calibration_path.write_text(json.dumps(document))


@pytest.mark.anyio
async def test_verify_calibration_measures_a_matching_calibration(cfg, document, engines):
    write(cfg, document)

    check = await verify_calibration(cfg, transport=engines.transport)

    assert check.status == "measured"
    assert check.engines == {"e0": "measured", "e1": "measured"}
    assert check.candidate_deadline_s == document["candidate_deadline_s"]
    assert check.longest_input_tokens == 100
    assert check.view()["status"] == "measured"


@pytest.mark.anyio
async def test_verify_calibration_without_a_path_is_uncalibrated(cfg):
    cfg.first_token_calibration_path = None
    assert (await verify_calibration(cfg)).status == "uncalibrated"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("content", "problem"),
    [(None, "is unreadable"), ("{", "is unreadable"), ("[]", "must be a JSON object")],
    ids=["missing", "not-json", "not-an-object"],
)
async def test_verify_calibration_rejects_an_unreadable_file(cfg, content, problem):
    if content is not None:
        cfg.first_token_calibration_path.write_text(content)

    check = await verify_calibration(cfg)

    assert check.status == "rejected"
    assert str(cfg.first_token_calibration_path) in check.problems[0]
    assert problem in check.problems[0]


@pytest.mark.anyio
async def test_verify_calibration_rejects_a_restarted_engine(cfg, document, engines):
    write(cfg, document)
    engines["e1"].start = 2000.0

    check = await verify_calibration(cfg, transport=engines.transport)

    assert check.status == "rejected"
    assert check.problems == ("e1 process differs from first-token calibration",)


@pytest.mark.anyio
async def test_verify_calibration_names_an_engine_whose_generation_is_unreadable(
    cfg, document, engines
):
    write(cfg, document)
    engines["e1"].statuses["/version"] = 503

    check = await verify_calibration(cfg, transport=engines.transport)

    assert check.status == "rejected"
    assert check.problems[0].startswith("e1 process generation unreadable")


@pytest.mark.anyio
async def test_verify_calibration_reads_only_the_live_engines(cfg, document, engines):
    write(cfg, document)
    engines["e1"].statuses["/version"] = 503

    check = await verify_calibration(cfg, live={"e0"}, transport=engines.transport)

    assert check.status == "measured"
    assert check.engines == {"e0": "measured"}


@pytest.mark.anyio
async def test_verify_calibration_requires_generation_evidence(cfg, document):
    del document["generations"]
    write(cfg, document)

    check = await verify_calibration(cfg)

    assert check.status == "rejected"
    assert "no process-generation evidence" in check.problems[-1]


UPGRADE = dataclasses.replace(COMPLETE_CONTRACT, engine_version="next")


def attested_document(tmp_path, engines, contract, *iids: str) -> dict[str, Any]:
    """Calibration document of engines that attest a contract."""
    document = calibration_document(fleet_config(tmp_path, *iids), engines)
    document["contract_fingerprint"] = contract.fingerprint()
    document["generations"] = {iid: engines[iid].attestation["attestation_digest"] for iid in iids}
    return document


@pytest.fixture
def upgrading(tmp_path, engines):
    """Fleet of four engines whose e2 and e3 run a next build, its builds and the calibrations."""
    path = tmp_path / "calibration.json"
    cfg = fleet_config(
        tmp_path,
        "e0",
        "e1",
        "e2",
        "e3",
        engine_contract=COMPLETE_CONTRACT,
        first_token_calibration_path=path,
    )
    builds = EngineBuilds.of_fleet(cfg.engine_contract)
    builds.accept(UPGRADE, ["e2", "e3"])
    for iid in ("e0", "e1"):
        engines.attest(iid)
    for iid in ("e2", "e3"):
        engines.attest(iid, engine_version="next")
        builds.record(iid, UPGRADE)
    document = attested_document(tmp_path, engines, COMPLETE_CONTRACT, "e0", "e1")
    part = attested_document(tmp_path, engines, UPGRADE, "e2", "e3")
    return cfg, builds, document, part


@pytest.mark.parametrize(
    ("key", "status", "upgraded"),
    [
        (UPGRADE.fingerprint(), "measured", "measured"),
        (COMPLETE_CONTRACT.fingerprint(), "uncalibrated", "uncalibrated"),
        (None, "uncalibrated", "uncalibrated"),
    ],
    ids=["next-build", "other-build", "missing"],
)
@pytest.mark.anyio
async def test_verify_calibration_reads_build_part_by_fingerprint(
    upgrading, engines, key, status, upgraded
):
    cfg, builds, document, part = upgrading
    write(cfg, document | ({"builds": {key: part}} if key else {}))

    check = await verify_calibration(cfg, transport=engines.transport, builds=builds)

    assert check.status == status
    expected = dict.fromkeys(["e0", "e1"], "measured") | dict.fromkeys(["e2", "e3"], upgraded)
    assert check.engines == expected


@pytest.mark.parametrize(
    ("covered", "label"),
    [(("e2", "e3"), "reused"), (("e2",), "uncalibrated"), ((), "uncalibrated")],
    ids=["whole-build", "partial", "missing"],
)
@pytest.mark.anyio
async def test_restarted_engines_keep_next_build_labels(
    upgrading, engines, tmp_path, covered, label
):
    cfg, builds, _, _ = upgrading
    document = attested_document(tmp_path, engines, COMPLETE_CONTRACT, "e0", "e1", "e2", "e3")
    if covered:
        part = attested_document(tmp_path, engines, UPGRADE, *covered)
        document["builds"] = {UPGRADE.fingerprint(): part}
    write(cfg, document)
    check = await verify_calibration(cfg, transport=engines.transport, builds=builds)

    restarted = check.at_starts(dict.fromkeys(["e0", "e3"], 1.0))

    assert (restarted.engines["e0"], restarted.engines["e3"]) == ("reused", label)


@pytest.mark.anyio
async def test_verify_calibration_labels_engine_missing_from_build_part(
    upgrading, engines, tmp_path
):
    cfg, builds, document, _ = upgrading
    part = attested_document(tmp_path, engines, UPGRADE, "e2")
    write(cfg, document | {"builds": {UPGRADE.fingerprint(): part}})

    check = await verify_calibration(cfg, transport=engines.transport, builds=builds)

    assert check.status == "uncalibrated"
    assert check.engines == dict.fromkeys(["e0", "e1", "e2"], "measured") | {"e3": "uncalibrated"}


def test_a_check_at_new_process_starts_reuses_the_calibration():
    check = CalibrationCheck(
        "measured",
        candidate_deadline_s=0.75,
        engines={"e0": "measured", "e1": "measured"},
        process_starts={"e0": 1000.0, "e1": 1000.0},
    )

    moved = check.at_starts({"e1": 2000.0})

    assert (moved.status, moved.engines) == ("reused", {"e0": "measured", "e1": "reused"})
    assert "reused for e1" in moved.summary(2.5)
    assert "measured on the running engines" in check.summary(2.5)


def test_a_check_without_engines_ignores_process_starts():
    check = CalibrationCheck("uncalibrated")
    assert check.at_starts({"e0": 1.0}) is check


def test_candidate_deadline_pads_the_larger_of_the_maximum_and_scaled_p99():
    samples = [0.1] * 99 + [1.0]
    assert candidate_deadline(samples) == pytest.approx((0.1, 1.0, 1.5))
    assert candidate_deadline([1.0, 2.0])[2] == pytest.approx(2.9)


@pytest.mark.parametrize("samples", [[], [0.1, -0.1], [float("nan")]])
def test_candidate_deadline_rejects_samples_that_are_not_completed_timings(samples):
    with pytest.raises(ValueError, match="finite completed timings"):
        candidate_deadline(samples)
