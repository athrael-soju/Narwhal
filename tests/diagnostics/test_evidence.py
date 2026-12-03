"""Tests for writing, verifying and checking directed KV evidence."""

from __future__ import annotations

import json
from hashlib import sha256

import pytest

from narwhal.config import FleetConfig
from narwhal.diagnostics.check.evidence import (
    check_directed_evidence,
    verify_directed_kv_evidence,
    write_directed_evidence,
)
from narwhal.diagnostics.check.report import Report
from narwhal.engines.validation import validation_pairs

SNAPSHOT = {
    "engine_version": "1.0.0",
    "process_start_time_seconds": 100.0,
    "attestation_digest": "a",
}


def passing_pairs(cfg) -> list[dict]:
    """Passing pair record for each eligible directed pair of a fleet."""
    return [
        {
            "producer": src,
            "consumer": dst,
            "status": "passed",
            "output_tokens": 4,
            "transfer_count_delta": 1.0,
            "transfer_seconds": 0.01,
            **{
                f"{side}_{phase}": SNAPSHOT
                for side in ("producer", "consumer")
                for phase in ("before", "after")
            },
        }
        for src, dst in validation_pairs(cfg.engines, mesh=True)
    ]


def digest(path) -> str:
    """SHA-256 digest of a file."""
    return sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def qualified(fleet, contract, write_fleet, save_profiles, profile, tmp_path):
    """Fleet config, fleet path and evidence file of a fleet with passing directed KV evidence."""
    path = write_fleet(fleet, {"engine_contract": contract})
    cfg = FleetConfig.load(path)
    save_profiles(cfg, profile("p0"), profile("d0"))
    evidence = tmp_path / "runs" / "evidence.json"
    rep = Report(pairs=passing_pairs(cfg))
    write_directed_evidence(cfg, rep, 1, evidence, path, digest(path), digest(cfg.profiles_path))
    return cfg, path, evidence


# The fixture fleet has no attestation URL, so every verification reports these two problems.
LIVE = [
    "p0 current identity is unavailable: p0 has no attestation URL",
    "d0 current identity is unavailable: d0 has no attestation URL",
]


@pytest.mark.anyio
async def test_written_evidence_passes_every_saved_check(qualified):
    cfg, path, evidence = qualified

    problems = await verify_directed_kv_evidence(cfg, path, evidence)

    assert sorted(problems) == sorted(LIVE)
    assert json.loads(evidence.read_text())["status"] == "passed"


@pytest.mark.parametrize(
    ("settings", "problem"),
    [
        pytest.param({"schema_version": 2}, "schema differs", id="schema"),
        pytest.param({"skipped": ["x"]}, "failed or skipped", id="skipped-gates"),
        pytest.param({"fleet_sha256": "0"}, "fleet changed", id="fleet"),
        pytest.param({"profile_sha256": "0"}, "profiles changed", id="profiles"),
        pytest.param({"contract_fingerprint": "0"}, "engine contract changed", id="contract"),
        pytest.param({"expected_pairs": []}, "pairs changed", id="pairs-changed"),
        pytest.param({"pairs": None}, "no pair records", id="no-pairs"),
        pytest.param({"repeats": 0}, "no valid repeat count", id="bad-repeats"),
        pytest.param({"repeats": 2}, "pair count differs", id="pair-count"),
        pytest.param({"pairs.0.status": "failed"}, "no complete passing", id="failed-pair"),
        pytest.param(
            {"pairs.0.transfer_seconds": 0},
            "lacks observed KV transfer",
            id="no-transfer",
        ),
        pytest.param({"pairs.0.producer_after": None}, "no producer process", id="no-snapshot"),
        pytest.param(
            {"pairs.0.consumer_after.attestation_digest": "b"},
            "changed during saved",
            id="process-changed",
        ),
        pytest.param(
            {
                "pairs.1.producer_before.attestation_digest": "b",
                "pairs.1.producer_after.attestation_digest": "b",
            },
            "differs across pair records",
            id="generation-differs",
        ),
    ],
)
@pytest.mark.anyio
async def test_verify_reports_each_way_saved_evidence_differs(qualified, change, settings, problem):
    cfg, path, evidence = qualified
    evidence.write_text(json.dumps(change(json.loads(evidence.read_text()), settings)))

    problems = await verify_directed_kv_evidence(cfg, path, evidence)

    assert any(problem in found for found in problems), problems


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        pytest.param(None, "unreadable", id="missing"),
        pytest.param("{", "unreadable", id="malformed"),
        pytest.param("[]", "must be an object", id="not-an-object"),
    ],
)
@pytest.mark.anyio
async def test_verify_rejects_an_unusable_evidence_file(qualified, text, problem):
    cfg, path, evidence = qualified
    if text is None:
        evidence.unlink()
    else:
        evidence.write_text(text)

    problems = await verify_directed_kv_evidence(cfg, path, evidence)

    assert len(problems) == 1
    assert problem in problems[0]


@pytest.mark.anyio
async def test_verify_requires_the_current_fleet_to_declare_a_contract(
    qualified, load_fleet, fleet
):
    _, path, evidence = qualified
    cfg = load_fleet(fleet)

    problems = await verify_directed_kv_evidence(cfg, path, evidence)

    assert "current fleet has no engine contract" in problems


def test_evidence_with_a_skipped_gate_records_a_failed_status(qualified, tmp_path):
    cfg, path, _ = qualified
    out = tmp_path / "again.json"

    write_directed_evidence(cfg, Report(skipped=["x"]), 0, out, path, "f", "p")

    document = json.loads(out.read_text())
    assert (document["status"], document["repeats"]) == ("failed", 1)
    assert document["expected_pairs"] == [
        list(pair) for pair in validation_pairs(cfg.engines, mesh=True)
    ]


def test_writing_evidence_requires_a_contract(load_fleet, fleet, write_fleet, tmp_path):
    with pytest.raises(ValueError, match="engine contract"):
        write_directed_evidence(
            load_fleet(fleet), Report(), 1, tmp_path / "e.json", write_fleet(fleet), "f", "p"
        )


@pytest.mark.anyio
async def test_check_fails_missing_pairs_and_a_changed_fleet_or_profile_store(qualified):
    cfg, path, _ = qualified
    rep = Report()

    await check_directed_evidence(cfg, None, rep, 1, path, "stale", None)

    pairs = validation_pairs(cfg.engines, mesh=True)
    assert rep.failed == [
        *(f"{src} -> {dst}: no current passing directed KV evidence" for src, dst in pairs),
        "fleet changed during directed KV qualification",
        "profile store changed during directed KV qualification",
    ]


@pytest.mark.anyio
async def test_check_fails_an_engine_whose_generation_differs_across_probes(qualified, change):
    cfg, path, _ = qualified
    pairs = passing_pairs(cfg)
    pairs[0] = change(pairs[0], {"producer_after": SNAPSHOT | {"attestation_digest": "b"}})
    rep = Report(pairs=pairs)

    await check_directed_evidence(cfg, None, rep, 1, path, digest(path), digest(cfg.profiles_path))

    assert "p0 process generation differs across directed KV probes" in rep.failed
    assert any("current process verification failed" in problem for problem in rep.failed)
