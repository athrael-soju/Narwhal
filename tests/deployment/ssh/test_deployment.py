"""Tests for the topology, run record lookups and status publication of an SSH deployment."""

from __future__ import annotations

import json
import os

import pytest

from narwhal.deployment.pipeline.deploy_graph import ENGINE, GROUP, HOST, ROUTER, ROUTER_PAIR
from narwhal.deployment.pipeline.runner.contract import Input
from narwhal.deployment.provision.discovery import derive_hosts
from narwhal.deployment.ssh.inputs import DESTINATIONS, placed
from narwhal.deployment.ssh.target.deployment import (
    Deployment,
    Topology,
    Unpassed,
    earlier_runs,
    newest_earlier_run,
    pulled_engine_images,
    recorded_roles,
    refused_images,
    stranded,
)

A = "deploy@host-a"


def test_the_topology_lists_hosts_engines_and_routers(paired_env, tmp_path):
    paired_env["NARWHAL_NODE_10_SSH"] = "deploy@host-d"
    topology = Topology(Deployment(tmp_path, paired_env))

    assert topology.instances(HOST) == ["node-1", "node-2", "node-10", "node-3"]
    assert topology.instances(ENGINE) == ["engine-1", "engine-2", "engine-10"]
    assert topology.instances(ROUTER) == ["node-1", "node-3"]
    assert topology.capable(ROUTER_PAIR, "") is True
    assert (topology.known(HOST), topology.known(GROUP)) == (True, False)


@pytest.mark.parametrize(
    "call",
    [
        lambda topology: topology.instances("planet"),
        lambda topology: topology.capable("teleport", ""),
    ],
    ids=["scope", "capability"],
)
def test_the_topology_refuses_an_unknown_scope_or_capability(env, tmp_path, call):
    with pytest.raises(ValueError, match="has no"):
        call(Topology(Deployment(tmp_path, env)))


def test_a_router_host_serves_its_own_router_url(paired_env, tmp_path):
    deployment = Deployment(tmp_path, paired_env)

    assert deployment.router_url("node-1") == "http://192.0.2.10:8000"
    assert deployment.router_url("node-3") == "http://192.0.2.12:8000"
    assert deployment.primary() == "node-1"


def test_recorded_names_the_attempt_of_a_passed_stage(env, write_record, entry):
    run = write_record(entry("access", "node-1"), entry("images", "node-1", status="failed"))
    deployment = Deployment(run, env)

    assert deployment.recorded("access", "node-1") == run / "stages/access/node-1/attempt-1"
    with pytest.raises(Unpassed, match=r"images\[node-1\] has not passed"):
        deployment.recorded("images", "node-1")


def test_recorded_roles_names_the_role_files_of_the_passed_roles_stage(write_record, entry):
    run = write_record(entry("roles", "node-1"))

    assert recorded_roles(run).parent == run / "stages/roles/node-1/attempt-1"


def test_recorded_roles_refuses_a_run_without_a_passed_roles_stage(write_record, entry):
    run = write_record(entry("roles", "node-1", status="failed"))

    with pytest.raises(ValueError, match="no roles stage passed"):
        recorded_roles(run)


def test_stranded_names_each_process_on_a_host_the_fleet_dropped(env, write_record, entry, run_id):
    gone = {"name": "load-balancer", "host": "node-9"}
    kept = {"name": "router", "host": "node-1", "container_id": "c" * 64}
    run = write_record(entry("router-start", "node-9", scope="router", processes=[gone, kept]))

    notes = stranded(run, env)

    assert len(notes) == 1
    assert f"docker stop narwhal-{run_id}-load-balancer" in notes[0]
    assert "on node-9" in notes[0]


def test_earlier_runs_name_a_sibling_run_of_these_engine_hosts(env, tmp_path, write_record):
    digest = Input.value(placed(env, derive_hosts(env), engines=True), DESTINATIONS).digest
    other = write_record(
        directory=tmp_path / "runs/old",
        inputs={"destinations": {"digest": digest, "source": DESTINATIONS}},
    )
    write_record(directory=tmp_path / "runs/unrelated")

    notes = earlier_runs(tmp_path / "runs/new", env)

    assert len(notes) == 1
    assert f"Give --run {other} to continue that run" in notes[0]


def test_newest_earlier_run_is_the_sibling_of_these_engine_hosts_written_last(
    env, tmp_path, write_record
):
    digest = Input.value(placed(env, derive_hosts(env), engines=True), DESTINATIONS).digest

    def same() -> dict:
        return {"destinations": {"digest": digest, "source": DESTINATIONS}}

    older = write_record(directory=tmp_path / "runs/older", inputs=same())
    newer = write_record(directory=tmp_path / "runs/newer", inputs=same())
    unrelated = write_record(directory=tmp_path / "runs/unrelated")
    os.utime(older / "run.json", (1, 1))
    os.utime(newer / "run.json", (2, 2))
    os.utime(unrelated / "run.json", (3, 3))

    assert newest_earlier_run(tmp_path / "runs/new", env) == newer
    assert newest_earlier_run(newer, env) == older


def test_newest_earlier_run_is_none_without_a_sibling_of_these_engine_hosts(
    env, tmp_path, write_record
):
    write_record(directory=tmp_path / "runs/unrelated")

    assert newest_earlier_run(tmp_path / "runs/new", env) is None


def test_images_of_a_paired_fleet_follow_the_release(paired_env, manifest):
    hosts = derive_hosts(paired_env)
    paired_env["NARWHAL_HAPROXY_IMAGE"] = manifest.reference("haproxy")

    assert refused_images(paired_env, hosts, manifest) == {}
    assert pulled_engine_images(paired_env, hosts, manifest) == {
        "node-1": (paired_env["NARWHAL_ENGINE_IMAGE"],),
        "node-2": (paired_env["NARWHAL_ENGINE_IMAGE"],),
        "node-3": (),
    }


def test_images_refuse_a_haproxy_image_the_release_does_not_pin(paired_env, manifest):
    hosts = derive_hosts(paired_env)

    refused = refused_images(paired_env, hosts, manifest)

    assert list(refused) == ["node-1"]
    assert "spec.images.haproxy" in refused["node-1"]
    assert pulled_engine_images(paired_env, hosts, manifest)["node-1"] is None


def test_images_without_a_release_tell_nothing(env):
    hosts = derive_hosts(env)

    assert refused_images(env, hosts, None) == {}
    assert pulled_engine_images(env, hosts, None) == {"node-1": None, "node-2": None}


@pytest.fixture
def rolled(env, write_record, entry):
    """Deployment whose roles stage passed on both hosts."""
    run = write_record(entry("roles", "node-1"), entry("roles", "node-2"))
    return Deployment(run, env)


def test_publish_status_writes_the_status_and_uploads_it_to_the_router_host(rolled, answer):
    answer(destination=A)

    assert rolled.publish_status() == []
    status = json.loads((rolled.directory / "deployment-status.json").read_text())
    assert status["schema"] == "narwhal.deployment-status"


def test_publish_status_warns_of_each_router_host_it_missed(rolled, answer):
    answer(stderr="narwhal-host: disk full\n", returncode=1, destination=A)

    warnings = rolled.publish_status()

    assert len(warnings) == 1
    assert warnings[0].startswith("node-1: the deployment status was not uploaded")


def test_publish_status_writes_nothing_without_a_run_record(env, tmp_path):
    assert Deployment(tmp_path, env).publish_status() == []
