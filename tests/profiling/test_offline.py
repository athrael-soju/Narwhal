"""Tests for profile refits, merges and copies."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from narwhal.engines.attestation import launch_digest
from narwhal.files import digest
from narwhal.profiling.model import Profile, nominal_profile
from narwhal.profiling.probe.offline import (
    copy_profile,
    merge_profiles,
    refit_saved_prefill,
    shared_generation,
)
from narwhal.profiling.store import METHOD_VERSION, ProfileStore

from .conftest import (
    COMPLETE_CONTRACT,
    NOMINAL,
    FakeEngine,
    colocated,
    fleet_config,
    measured,
    write_source,
)

LENGTHS = (256, 1024, 4096)


def warm_samples() -> list[dict[str, Any]]:
    """Warm and cold samples of six cases, timed by the fake engine's prefill curve."""
    samples = []
    for prefix in (512, 1024, 2048):
        for suffix in (100, 300):
            case = {"target_prefix": prefix, "target_suffix": suffix}
            seconds = FakeEngine.prefill_s(prefix + suffix) - FakeEngine.prefill_s(prefix)
            samples.append(
                case
                | {"state": "warm", "prefix_tokens": prefix}
                | {"suffix_tokens": suffix, "seconds": seconds}
            )
            samples.append(
                case
                | {"state": "cold", "prefix_tokens": 0}
                | {
                    "suffix_tokens": prefix + suffix,
                    "seconds": FakeEngine.prefill_s(prefix + suffix),
                }
            )
    return samples


def sample_row(iid: str, **changes: Any) -> dict[str, Any]:
    """Sidecar row of an engine with prefill samples, a profile and generation evidence."""
    profile = Profile(
        **measured(iid, ttft_c=0.5, decode_prefill_slowdown=1.0, decode_prefill_max_share=0.5)
    )
    row = {
        "prefill": [[n, FakeEngine.prefill_s(n)] for n in LENGTHS for _ in range(3)],
        "profile": asdict(profile),
        "generation_evidence": {"engine": {"version": "0.1"}},
    }
    return row | changes


@pytest.fixture
def sidecar(tmp_path) -> Path:
    """Sample sidecar for engines e0 and e1."""
    path = tmp_path / "saved.samples.json"
    path.write_text(json.dumps({"engines": {"e0": sample_row("e0"), "e1": sample_row("e1")}}))
    return path


def test_refit_rebuilds_prefill_and_keeps_the_decode_fit(sidecar, tmp_path, capsys):
    out = tmp_path / "refit" / "profiles.json"

    assert refit_saved_prefill(sidecar, out, {"e0", "e1"}) == 0

    profile = ProfileStore(out).get("e0")
    assert (profile.ttft_a, profile.ttft_b, profile.ttft_c) == pytest.approx(
        (1e-8, 1e-4, 0.01), rel=1e-6
    )
    assert profile.tpot_slope == Profile(**measured()).tpot_slope
    assert profile.decode_prefill_slowdown is None
    record = json.loads(out.with_suffix(".samples.json").read_text())
    assert (record["method_version"], record["prefill_refit_source"]) == (
        METHOD_VERSION,
        str(sidecar),
    )
    assert record["engines"]["e0"]["profile"] == asdict(profile)
    assert "refitted 2 profile(s)" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("queue", "queue_c"),
    [
        pytest.param(None, None, id="no-bursts"),
        pytest.param(
            [[16, n, 16 * FakeEngine.prefill_s(n)] for n in (1024, 4096)], 0.01, id="bursts"
        ),
    ],
)
def test_refit_fits_the_queue_time_to_the_new_curve(tmp_path, queue, queue_c):
    sidecar = tmp_path / "saved.samples.json"
    old = asdict(Profile(**measured("e0", ttft_c=0.5, ttft_queue_b=0.0, ttft_queue_c=0.2)))
    row = sample_row("e0", profile=old)
    if queue is not None:
        row["prefill_queue"] = {"samples": queue, "queue_b": 0.0, "queue_c": 0.2}
    sidecar.write_text(json.dumps({"engines": {"e0": row}}))
    out = tmp_path / "profiles.json"

    refit_saved_prefill(sidecar, out, {"e0"})

    fitted = ProfileStore(out).get("e0").ttft_queue_c
    assert fitted == (None if queue_c is None else pytest.approx(queue_c, rel=1e-3))


def test_refit_fits_saved_warm_samples(tmp_path):
    sidecar = tmp_path / "saved.samples.json"
    row = sample_row("e0", cached_prefill={"samples": warm_samples()})
    sidecar.write_text(json.dumps({"engines": {"e0": row}}))
    out = tmp_path / "profiles.json"

    refit_saved_prefill(sidecar, out, {"e0"})

    profile = ProfileStore(out).get("e0")
    assert (profile.cached_min_prefix_tokens, profile.cached_max_suffix_tokens) == (512, 300)
    assert (
        json.loads(out.with_suffix(".samples.json").read_text())["engines"]["e0"]["cached_prefill"][
            "cv_mape"
        ]
        < 0.01
    )


@pytest.mark.parametrize(
    "cached",
    [
        {"samples": [], "reason": "engine exports no prefix-cache hit counter"},
        {
            "samples": [
                {
                    "state": "warm",
                    "prefix_tokens": 1,
                    "suffix_tokens": 1,
                    "seconds": 1,
                    "target_prefix": 1,
                    "target_suffix": 1,
                }
            ]
        },
    ],
    ids=["kept-reason", "unfittable"],
)
def test_refit_records_why_warm_samples_stay_unfitted(tmp_path, cached):
    sidecar = tmp_path / "saved.samples.json"
    sidecar.write_text(json.dumps({"engines": {"e0": sample_row("e0", cached_prefill=cached)}}))
    out = tmp_path / "profiles.json"

    refit_saved_prefill(sidecar, out, {"e0"})

    assert ProfileStore(out).get("e0").cached_ttft_a is None
    saved = json.loads(out.with_suffix(".samples.json").read_text())["engines"]["e0"]
    assert saved["cached_prefill"]["reason"]


@pytest.mark.parametrize(
    ("row", "message"),
    [
        ({"prefill": None}, "e0: saved prefill samples are missing"),
        ({"prefill": [[1, 2, 3]]}, "e0: saved prefill samples are invalid"),
        ({"prefill": [[1, "2"]]}, "e0: saved prefill samples are invalid"),
        ({"profile": {"iid": "e0"}}, "e0: saved profile evidence is invalid"),
        ({"profile": asdict(Profile(**measured("e9")))}, "e0: saved profile identity differs"),
        ({"generation_evidence": None}, "e0: saved samples lack generation evidence"),
        ({"prefill_block_tokens": 0}, "e0: saved prefill block size is invalid"),
        ({"cached_prefill": {"samples": [{"state": "hot"}]}}, "e0: saved cached prefill samples"),
        (
            {
                "cached_prefill": {
                    "samples": [
                        {"state": "warm", "prefix_tokens": 1, "suffix_tokens": 1, "seconds": 1}
                    ]
                }
            },
            "e0: saved cached prefill samples",
        ),
    ],
    ids=[
        "no-prefill",
        "point",
        "value",
        "profile",
        "identity",
        "generation",
        "block",
        "state",
        "case",
    ],
)
def test_refit_rejects_invalid_saved_evidence(tmp_path, row, message):
    sidecar = tmp_path / "saved.samples.json"
    sidecar.write_text(json.dumps({"engines": {"e0": sample_row("e0") | row}}))
    with pytest.raises(ValueError, match=message):
        refit_saved_prefill(sidecar, tmp_path / "profiles.json", {"e0"})


@pytest.mark.parametrize(
    ("record", "message"),
    [([], "invalid profile samples"), ({"engines": {}}, "cover every configured engine")],
    ids=["not-a-sidecar", "coverage"],
)
def test_refit_rejects_a_sidecar_that_misses_the_fleet(tmp_path, record, message):
    sidecar = tmp_path / "saved.samples.json"
    sidecar.write_text(json.dumps(record))
    with pytest.raises(ValueError, match=message):
        refit_saved_prefill(sidecar, tmp_path / "profiles.json", {"e0"})


@pytest.mark.parametrize("existing", ["profiles.json", "profiles.samples.json"])
def test_offline_modes_refuse_an_existing_output(sidecar, tmp_path, existing):
    (tmp_path / existing).write_text("{}")
    with pytest.raises(FileExistsError, match=existing):
        refit_saved_prefill(sidecar, tmp_path / "profiles.json", {"e0", "e1"})
    with pytest.raises(FileExistsError, match=existing):
        merge_profiles([sidecar], tmp_path / "profiles.json", {"e0"})


def test_merge_combines_stores_and_records_each_source(tmp_path, capsys):
    first = write_source(tmp_path / "a", measured("e0"), measured("e2"))
    second = write_source(tmp_path / "b", measured("e1"))
    out = tmp_path / "merged" / "profiles.json"

    assert merge_profiles([first, second], out, {"e0", "e1"}) == 0

    assert sorted(profile.iid for profile in ProfileStore(out).all_profiles()) == ["e0", "e1"]
    sources = json.loads(out.with_suffix(".samples.json").read_text())["sources"]
    assert sources[0] == {
        "profiles": "../a/profiles.json",
        "profiles_sha256": digest(first),
        "samples": "../a/profiles.samples.json",
        "samples_sha256": digest(first.with_suffix(".samples.json")),
    }
    assert "left out profiles for engines outside the fleet: e2" in capsys.readouterr().out


def test_a_later_store_replaces_an_earlier_variant_and_a_merged_store_is_a_source(tmp_path, capsys):
    first = write_source(tmp_path / "a", measured("e0"), measured("e1"))
    second = write_source(tmp_path / "b", measured("e1", ttft_c=0.3))
    merged = tmp_path / "m" / "profiles.json"
    merge_profiles([first, second], merged, {"e0", "e1"})
    out = tmp_path / "again" / "profiles.json"

    merge_profiles([merged], out, {"e0", "e1"})

    assert ProfileStore(out).get("e1").ttft_c == 0.3
    assert f"e1: {second} replaces the profile from {first}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("sources", "message"),
    [
        (
            lambda d: [write_source(d / "a", measured("e0"), evidence=False)],
            "profile e0 lacks matching measurement evidence",
        ),
        (
            lambda d: [write_source(d / "a", measured("e0"))],
            "merged profiles miss fleet engines: e1",
        ),
        (
            lambda d: [write_source(d / "a", measured("e0"), measured("e1"))] * 2,
            "duplicate measured profile variant",
        ),
        (lambda d: [write_source(d / "a")], "empty source profiles"),
    ],
    ids=["evidence", "coverage", "duplicate", "empty"],
)
def test_merge_rejects_sources_it_cannot_combine(tmp_path, sources, message):
    with pytest.raises(ValueError, match=message):
        merge_profiles(sources(tmp_path), tmp_path / "profiles.json", {"e0", "e1"})
    assert not (tmp_path / "profiles.json").exists()


def test_merge_requires_each_source_sidecar(tmp_path):
    source = write_source(tmp_path / "a", measured("e0"))
    source.with_suffix(".samples.json").unlink()
    with pytest.raises(FileNotFoundError, match="missing source measurement sidecar"):
        merge_profiles([source], tmp_path / "profiles.json", {"e0"})


LAUNCH = {"args": ["--port", "8000"], "model_sha256": "m" * 8, "launch_sha256": "0" * 64}


@pytest.fixture
def member(tmp_path, engines):
    """Contract fleet with a measured profile for e0 and an e1 that attests the same launch."""
    cfg = fleet_config(tmp_path, engine_contract=COMPLETE_CONTRACT)
    engines.attest("e0", LAUNCH)
    engines.attest("e1", LAUNCH | {"launch_sha256": "1" * 64})
    engines["e1"].kv_capacity = 100_000
    bound = launch_digest(COMPLETE_CONTRACT.fields(), LAUNCH)
    row = measured("e0", generation_digest=bound)
    ProfileStore(cfg.profiles_path, load=False).put(Profile(**row))
    evidence = {"e0": {"profile": row, "generation_evidence": engines["e0"].attestation}}
    cfg.profiles_path.with_suffix(".samples.json").write_text(json.dumps({"engines": evidence}))
    return cfg


async def copy(cfg, engines, tmp_path, source="e0", target="e1"):
    """Copy the profile of one engine to another into a fresh store."""
    return await copy_profile(
        cfg, source, target, tmp_path / "copied.json", transport=engines.transport
    )


@pytest.mark.anyio
async def test_copy_binds_the_member_profile_to_the_new_engine(member, engines, tmp_path):
    assert await copy(member, engines, tmp_path) == 0

    copied = ProfileStore(tmp_path / "copied.json").get("e1")
    assert copied == Profile(
        **measured(
            "e1",
            generation_digest=launch_digest(
                COMPLETE_CONTRACT.fields(), LAUNCH | {"launch_sha256": "1" * 64}
            ),
        )
    )
    record = json.loads((tmp_path / "copied.samples.json").read_text())["engines"]["e1"]
    assert record["copied_from"]["iid"] == "e0"
    assert record["copied_from"]["kv_capacity_tokens"] == 100_000
    assert record["generation_evidence"] == engines["e1"].attestation


def edit_store(cfg, *rows):
    """Replace the rows of the fleet's profile store."""
    cfg.profiles_path.unlink()
    store = ProfileStore(cfg.profiles_path, load=False)
    for row in rows:
        store.put(row)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda cfg, engines: setattr(cfg, "engine_contract", None), "complete engine_contract"),
        (
            lambda cfg, engines: edit_store(cfg, Profile(**measured("e1"))),
            "holds no profile for e0",
        ),
        (
            lambda cfg, engines: edit_store(
                cfg, Profile(**measured("e0")), Profile(**measured("e1"))
            ),
            "already holds a profile for e1",
        ),
        (
            lambda cfg, engines: edit_store(
                cfg,
                nominal_profile("e0", **NOMINAL),
            ),
            "nominal profile",
        ),
        (
            lambda cfg, engines: edit_store(cfg, Profile(**colocated("e0", "g0", 1, 1, "decode"))),
            "shared-device group g0",
        ),
        (
            lambda cfg, engines: edit_store(cfg, Profile(**measured("e0", ttft_c=0.9))),
            "lacks matching measurement evidence",
        ),
        (
            lambda cfg, engines: engines.attest("e1", LAUNCH | {"model_sha256": "other"}),
            "e1 runs generation",
        ),
        (
            lambda cfg, engines: setattr(engines["e1"], "kv_capacity", 90_000),
            "e1 KV capacity is 90000 tokens",
        ),
        (
            lambda cfg, engines: setattr(engines["e1"], "kv_capacity", None),
            "e1 KV capacity is unreadable",
        ),
    ],
    ids=[
        "contract",
        "source",
        "taken",
        "nominal",
        "colocated",
        "evidence",
        "launch",
        "capacity",
        "no-capacity",
    ],
)
async def test_copy_refuses_a_profile_that_does_not_fit_the_new_engine(
    member, engines, tmp_path, change, message
):
    change(member, engines)
    with pytest.raises(ValueError, match=message):
        await copy(member, engines, tmp_path)

    assert not (tmp_path / "copied.json").exists()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("target", "message"),
    [
        ("e9", "e9 is not an engine in the fleet file"),
        ("e0", "names the engine that --only selects"),
    ],
    ids=["outside-fleet", "itself"],
)
async def test_copy_refuses_a_target_outside_the_fleet_or_the_member_itself(
    member, engines, tmp_path, target, message
):
    with pytest.raises(ValueError, match=message):
        await copy(member, engines, tmp_path, target=target)


@pytest.mark.anyio
async def test_copy_refuses_member_evidence_from_another_generation(member, engines, tmp_path):
    samples = member.profiles_path.with_suffix(".samples.json")
    record = json.loads(samples.read_text())
    record["engines"]["e0"]["generation_evidence"]["launch_digest"] = "sha256:other"
    samples.write_text(json.dumps(record))

    with pytest.raises(ValueError, match="e0 generation evidence does not match its profile"):
        await copy(member, engines, tmp_path)


def test_shared_generation_needs_verified_launch_evidence():
    contract = COMPLETE_CONTRACT.fields()
    payload = {
        "contract": contract,
        "launch": LAUNCH,
        "launch_digest": launch_digest(contract, LAUNCH),
    }
    assert shared_generation(payload) == launch_digest(
        contract, {k: v for k, v in LAUNCH.items() if k != "launch_sha256"}
    )
    assert shared_generation(payload | {"launch_digest": "sha256:other"}) is None
    assert shared_generation({"contract": contract}) is None
