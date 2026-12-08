"""Tests for the calibration round schedules, the reuse of a base and the calibration run."""

from __future__ import annotations

import itertools
import json

import pytest

from narwhal.config import EngineSpec
from narwhal.profiling.probe.calibrate import (
    calibrate,
    calibration_rounds,
    exclusive_rounds,
    reusable_groups,
    role_phases,
)
from narwhal.types import Role

from .conftest import calibration_document, fleet_config

IIDS = ["e0", "e1", "e2", "e3", "e4"]
MESH = [(a, b) for a, b in itertools.permutations(IIDS, 2)]


@pytest.mark.parametrize(
    "slots",
    [
        {iid: iid for iid in IIDS},
        {"e0": "g0", "e1": "g0", "e2": "g1", "e3": "g1", "e4": "g2"},
    ],
    ids=["own-devices", "shared-devices"],
)
def test_calibration_rounds_cover_every_pair_once_without_a_slot_producing_or_consuming_twice(
    slots,
):
    rounds = calibration_rounds(MESH, slots)

    assert sorted(pair for members in rounds for pair in members) == sorted(MESH)
    for members in rounds:
        producers = [slots[src] for src, _ in members]
        consumers = [slots[dst] for _, dst in members]
        assert len(set(producers)) == len(producers)
        assert len(set(consumers)) == len(consumers)


def test_calibration_rounds_use_as_few_rounds_as_the_busiest_slot_needs():
    assert len(calibration_rounds(MESH, {iid: iid for iid in IIDS})) == len(IIDS) - 1


def test_role_phases_give_each_engine_one_role_per_phase():
    phases = role_phases(MESH)

    assert sorted(pair for phase in phases for pair in phase) == sorted(MESH)
    for phase in phases:
        assert not {src for src, _ in phase} & {dst for _, dst in phase}


def test_exclusive_rounds_use_each_slot_once_per_round():
    slots = {"e0": "g0", "e1": "g0", "e2": "g1", "e3": "g2", "e4": "g3"}

    rounds = exclusive_rounds(MESH, slots)

    assert sorted(pair for members in rounds for pair in members) == sorted(MESH)
    for members in rounds:
        used = [{slots[src], slots[dst]} for src, dst in members]
        assert len(set().union(*used)) == sum(len(pair) for pair in used)


@pytest.fixture
def cfg(tmp_path):
    """Fleet config with two engines."""
    return fleet_config(tmp_path)


GROUPS = [("e0", "e1", 100), ("e1", "e0", 100)]


def test_reusable_groups_keep_complete_groups_of_unchanged_engines(cfg, engines):
    base = calibration_document(cfg, engines)
    base["groups"][1]["captured_at_unix"] = 1.8e9
    generations = {iid: engines.digest(iid) for iid in ("e0", "e1")}
    starts = {iid: engines[iid].start for iid in ("e0", "e1")}

    kept = reusable_groups(cfg, base, GROUPS, (100,), 100, generations, starts)

    assert {key: (len(rows), at) for key, (rows, at) in kept.items()} == {
        ("e0", "e1", 100): (100, 1.7e9),
        ("e1", "e0", 100): (100, 1.8e9),
    }


@pytest.mark.parametrize(
    "change",
    [
        lambda base: base.update(engine_urls={"e0": "http://e0:8000", "e1": "http://moved"}),
        lambda base: base["generations"].update(e1="sha256:old"),
        lambda base: base["process_starts"].update(e1=1.0),
        lambda base: base.update(generation_errors=["e1: HTTPError: unreachable"]),
        lambda base: base.update(changed_generations=["e1"]),
    ],
    ids=["moved", "new-launch", "restarted", "unreadable", "changed"],
)
def test_reusable_groups_drop_groups_of_a_changed_engine(cfg, engines, change):
    base = calibration_document(cfg, engines)
    change(base)
    generations = {iid: engines.digest(iid) for iid in ("e0", "e1")}
    starts = {iid: engines[iid].start for iid in ("e0", "e1")}

    assert reusable_groups(cfg, base, GROUPS, (100,), 100, generations, starts) == {}


def test_reusable_groups_drop_a_group_with_a_missing_attempt(cfg, engines):
    base = calibration_document(cfg, engines)
    base["attempts"][5]["status"] = "failed_prefill"
    generations = {iid: engines.digest(iid) for iid in ("e0", "e1")}
    starts = {iid: engines[iid].start for iid in ("e0", "e1")}

    kept = reusable_groups(cfg, base, GROUPS, (100,), 100, generations, starts)

    assert list(kept) == [("e1", "e0", 100)]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("schema_version", 2),
        ("model", "other"),
        ("input_tokens", [200]),
        ("samples_per_group", 50),
        ("contract_fingerprint", "abc"),
    ],
)
def test_reusable_groups_reject_a_base_from_another_run(cfg, engines, name, value):
    base = calibration_document(cfg, engines) | {name: value}
    with pytest.raises(ValueError, match=f"calibration base .*{name.split('_')[0]}"):
        reusable_groups(cfg, base, GROUPS, (100,), 100, {}, {})


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"input_tokens": ()}, "positive token counts"),
        ({"input_tokens": (100, 0)}, "positive token counts"),
        ({"input_tokens": (100, 100)}, "duplicate counts"),
        ({"samples_per_group": 0}, "--samples"),
        ({"observation_timeout_s": 2.5}, "--observation-timeout-s"),
        ({"observation_timeout_s": 601.0}, "--observation-timeout-s"),
        ({"pairs_with": "e9"}, "--pairs-with names e9"),
    ],
)
async def test_calibrate_rejects_invalid_options_before_any_request(
    cfg, tmp_path, options, message
):
    arguments = {
        "input_tokens": (100,),
        "samples_per_group": 100,
        "observation_timeout_s": 10.0,
        "out": tmp_path / "calibration.json",
    }
    with pytest.raises(ValueError, match=message):
        await calibrate(cfg, **arguments | options)


@pytest.mark.anyio
async def test_calibrate_refuses_an_existing_output(cfg, tmp_path):
    out = tmp_path / "calibration.json"
    out.write_text("{}")
    with pytest.raises(ValueError, match="already exists"):
        await calibrate(
            cfg, input_tokens=(100,), samples_per_group=1, observation_timeout_s=10, out=out
        )


@pytest.mark.anyio
async def test_calibrate_requires_a_base_object(cfg, tmp_path):
    base = tmp_path / "base.json"
    base.write_text("[]")
    with pytest.raises(ValueError, match="base must be a JSON object"):
        await calibrate(
            cfg,
            input_tokens=(100,),
            samples_per_group=1,
            observation_timeout_s=10,
            out=tmp_path / "calibration.json",
            base=base,
        )


@pytest.mark.anyio
async def test_calibrate_requires_a_role_permitted_pair(cfg, tmp_path):
    cfg.engines = [
        EngineSpec("e0", "http://e0:8000", Role.PREFILL, pin=True),
        EngineSpec("e1", "http://e1:8000", Role.PREFILL, pin=True),
    ]
    with pytest.raises(ValueError, match="role-permitted engine pair"):
        await calibrate(
            cfg,
            input_tokens=(100,),
            samples_per_group=1,
            observation_timeout_s=10,
            out=tmp_path / "calibration.json",
        )


@pytest.fixture
def local(tmp_path, engines, routed):
    """Fleet config with two engines on loopback ports, served by the fake engines."""
    routed(engines.transport)
    cfg = fleet_config(tmp_path)
    cfg.engines = [EngineSpec("e0", "http://127.0.0.1:1"), EngineSpec("e1", "http://127.0.0.1:2")]
    return cfg


@pytest.mark.anyio
async def test_calibrate_records_each_failed_attempt_in_an_incomplete_calibration(
    local, tmp_path, capsys
):
    out = tmp_path / "runs" / "calibration.json"

    status = await calibrate(
        local, input_tokens=(100,), samples_per_group=2, observation_timeout_s=10, out=out
    )

    document = json.loads(out.read_text())
    assert status == 1
    assert document["status"] == "incomplete"
    assert [(g["producer"], g["completed"], g["failed"]) for g in document["groups"]] == [
        ("e0", 0, 2),
        ("e1", 0, 2),
    ]
    assert {a["status"] for a in document["attempts"]} == {"failed_prefill"}
    assert set(document["seconds"]) == {"role_switch", "prefill", "decode"}
    assert "0/2 completed, 2 failed" in capsys.readouterr().out


@pytest.mark.anyio
async def test_calibrate_reuses_every_group_of_a_matching_base(local, engines, tmp_path):
    base = tmp_path / "base.json"
    base.write_text(json.dumps(calibration_document(local, engines)))
    out = tmp_path / "calibration.json"

    status = await calibrate(
        local,
        input_tokens=(100,),
        samples_per_group=100,
        observation_timeout_s=10,
        out=out,
        base=base,
    )

    document = json.loads(out.read_text())
    assert status == 0
    assert document["status"] == "complete"
    assert document["calibration_base"] == str(base)
    assert document["seconds"] == {}
    assert [g["captured_at_unix"] for g in document["groups"]] == [1.7e9, 1.7e9]
