"""Tests for the derivation of cache groups."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from narwhal.deployment.capacity.cache_groups import (
    EVIDENCE,
    derive,
    geometry_digest,
    group_of,
    representatives,
)
from narwhal.deployment.kubernetes.target.deployment import Topology as KubernetesTopology
from narwhal.deployment.ssh.target.deployment import Topology as SshTopology
from tests.deployment.capacity.conftest import IMAGE, MODEL, layout, sha, transfer

ROLES = ("engine-1", "engine-2", "engine-3")


@pytest.fixture
def discovery(tmp_path):
    """Writer of the launch records, package and geometry sources of three engines."""

    def write(backend="vllm", **changes):
        base, package = tmp_path / "discover", tmp_path / "package"
        (base / "config").mkdir(parents=True)
        (base / "observed.json").write_text(
            json.dumps({"image_id": IMAGE, "model_sha256": sha(MODEL)})
        )
        engines, sources = {}, {}
        for number, role in enumerate(ROLES, start=1):
            launch = {
                "accelerator": "gpu-a",
                "tensor_parallel_size": 1,
                "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
                "gpu_ids": [str(number)],
                "runtime": {"backend": backend},
                "transfer": {"transport": "ucx_tcp"},
                "sources": {"runtime": "observed.json"},
            }
            engines[role] = launch | changes.get(role, {})
            packaged = package / f"node-{number}" / f"engine-launch.{role}.json"
            packaged.parent.mkdir(parents=True)
            packaged.write_text(json.dumps(launch))
            source = tmp_path / f"{role}.json"
            if backend == "sglang":
                source.write_bytes(transfer(launch_config_sha256=sha(packaged.read_bytes())))
            else:
                source.write_bytes(layout(packaged.read_bytes()))
            sources[role] = source
        config = base / "config" / "engine-launch.json"
        config.write_text(
            json.dumps({"schema": "narwhal.engine-launch", "schema_version": 1, "engines": engines})
        )
        return config, sources, package

    return write


def test_derive_groups_alike_engines_behind_their_lowest_numbered_role(discovery, tmp_path):
    config, layouts, package = discovery()
    page = json.loads(layouts["engine-2"].read_text())
    page["ranks"][0]["layers"][0]["page_bytes"] = 2
    layouts["engine-2"].write_text(json.dumps(page))

    result = derive(config, layouts, {}, package, tmp_path / "out")

    assert [(group["representative"], group["roles"]) for group in result["groups"]] == [
        ("engine-1", ["engine-1", "engine-3"]),
        ("engine-2", ["engine-2"]),
    ]
    assert result["engines"]["engine-3"]["group"] == result["groups"][0]["id"]
    recorded = tmp_path / "out"
    assert json.loads((recorded / "cache-groups.json").read_text()) == result
    assert representatives(recorded) == ["engine-1", "engine-2"]
    assert group_of(recorded, "engine-3")["representative"] == "engine-1"


def test_derive_groups_sglang_engines_by_their_measured_handoffs(discovery, tmp_path):
    config, transfers, package = discovery("sglang")

    result = derive(config, {}, transfers, package, tmp_path / "out")

    assert [group["roles"] for group in result["groups"]] == [list(ROLES)]
    assert result["groups"][0]["geometry"]["kind"] == "transfer_record"


def edit(path, change):
    """Apply a change to the document of a JSON file."""
    document = json.loads(path.read_text())
    change(document)
    path.write_text(json.dumps(document))


@pytest.mark.parametrize(
    ("damage", "match"),
    [
        pytest.param(
            lambda config, layouts: layouts.pop("engine-2"),
            "engine-2: its engine needs --cache-layout",
            id="no-layout",
        ),
        pytest.param(
            lambda config, layouts: layouts.update({"engine-9": layouts["engine-1"]}),
            "engine-9: not a role",
            id="unknown-role",
        ),
        pytest.param(
            lambda config, layouts: edit(layouts["engine-2"], lambda d: d.update(image="other")),
            "engine-2: .*another image",
            id="other-image",
        ),
        pytest.param(
            lambda config, layouts: edit(
                layouts["engine-2"], lambda d: d.update(launch_config_sha256="0")
            ),
            "engine-2: .*another launch record",
            id="other-launch",
        ),
        pytest.param(
            lambda config, layouts: edit(layouts["engine-2"], lambda d: d.update(ranks=[])),
            "engine-2: .*TP ranks once",
            id="no-ranks",
        ),
        pytest.param(
            lambda config, layouts: edit(
                config, lambda d: d["engines"]["engine-3"].update(gpu_ids=["9"])
            ),
            "engine-3: the package's launch record differs",
            id="package-differs",
        ),
        pytest.param(
            lambda config, layouts: edit(config, lambda d: d.update(schema_version=2)),
            "expected a narwhal.engine-launch version 1",
            id="launch-version",
        ),
    ],
)
def test_derive_refuses_a_geometry_source_of_another_launch(discovery, tmp_path, damage, match):
    config, layouts, package = discovery()
    damage(config, layouts)

    with pytest.raises(ValueError, match=match):
        derive(config, layouts, {}, package, tmp_path / "out")


def test_derive_refuses_a_transfer_record_of_another_launch(discovery, tmp_path):
    config, transfers, package = discovery("sglang")
    edit(transfers["engine-1"], lambda d: d.update(launch_config_sha256="0"))

    with pytest.raises(ValueError, match="engine-1: the transfer record was measured"):
        derive(config, {}, transfers, package, tmp_path / "out")


def test_derive_refuses_a_transfer_record_measured_at_another_page_size(discovery, tmp_path):
    config, transfers, package = discovery("sglang")
    for role in ROLES:
        edit(config, lambda d, role=role: d["engines"][role]["runtime"].update(block_size=64))
    for packaged in package.glob("*/engine-launch.*.json"):
        edit(packaged, lambda d: d["runtime"].update(block_size=64))

    with pytest.raises(ValueError, match="engine-1: the transfer record was measured"):
        derive(config, {}, transfers, package, tmp_path / "out")


def test_derive_keeps_the_evidence_of_an_earlier_derivation(discovery, tmp_path):
    config, layouts, package = discovery()
    derive(config, layouts, {}, package, tmp_path / "out")

    with pytest.raises(FileExistsError):
        derive(config, layouts, {}, package, tmp_path / "out")


@pytest.mark.parametrize("topology", [SshTopology, KubernetesTopology], ids=["ssh", "kubernetes"])
@pytest.mark.parametrize("relation", ["group", "group_edges"])
def test_an_engine_without_a_recorded_group_has_no_relations(tmp_path, topology, relation):
    groups = [{"roles": ["engine-1"], "representative": "engine-1"}]
    (tmp_path / EVIDENCE).write_text(json.dumps({"groups": groups}))
    deployment = SimpleNamespace(recorded=lambda stage: tmp_path)

    assert list(topology(deployment).related(relation, "engine-2")) == []


def test_geometry_digest_ignores_the_plan_digest_of_the_launch_directory(tmp_path):
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    first.write_bytes(layout(b"{}"))
    second.write_text(json.dumps(json.loads(first.read_text()) | {"plan_sha256": "0" * 64}))

    assert geometry_digest(first) == geometry_digest(second)
    assert geometry_digest(first).startswith("sha256:")
