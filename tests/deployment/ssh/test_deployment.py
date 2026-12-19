"""Tests for the topology, run record lookups and status publication of an SSH deployment."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from narwhal.deployment.capacity import cache_groups
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.pipeline.deploy_graph import ENGINE, GROUP, HOST, ROUTER, ROUTER_PAIR
from narwhal.deployment.pipeline.graph import INPUT
from narwhal.deployment.pipeline.runner.contract import Input, Outcome, StageFailed
from narwhal.deployment.provision.discovery import derive_hosts, derive_topology
from narwhal.deployment.provision.images import remote_dir
from narwhal.deployment.spec.hosts import SSH
from narwhal.deployment.ssh.inputs import DESTINATIONS, placed
from narwhal.deployment.ssh.target.deployment import (
    Deployment,
    Topology,
    Unpassed,
    earlier_runs,
    newest_earlier_run,
    nvidia_smi_topology,
    pulled_engine_images,
    recorded_roles,
    refused_images,
    stranded,
)
from narwhal.deployment.ssh.target.engines import Engines
from tests.deployment.spec.conftest import observed

A, B = "deploy@host-a", "deploy@host-b"
RUN_ID = "0123456789abcdef0123456789abcdef"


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


def read_gpus(env, tmp_path):
    """GPU product and NVLink that nvidia-smi gives for the engines of a fleet."""
    found = nvidia_smi_topology(env, SSH(env, tmp_path / "logs"), derive_hosts(env))
    return found.gpu_product, found.nvlink


MIXED = ("NVIDIA B200",) * 4 + ("NVIDIA H100 80GB HBM3",) * 4


@pytest.mark.parametrize(
    ("change", "found"),
    [
        ({}, ("NVIDIA B200", True)),
        ({"unlinked": ((0, 7),)}, ("NVIDIA B200", False)),
        ({"matrix": ""}, ("NVIDIA B200", False)),
        ({"matrix": "GPU0 GPU1\nGPU0 X\n"}, ("NVIDIA B200", False)),
        ({"products": MIXED}, ("", False)),
        ({"products": ("NVIDIA B200",)}, ("", False)),
    ],
    ids=["mesh", "one-pair-unlinked", "no-matrix", "unparsed-matrix", "two-products", "one-gpu"],
)
def test_nvidia_smi_gives_the_product_and_nvlink_that_discover_derives(
    env, tmp_path, answer, smi, change, found
):
    one_host = env | {"NARWHAL_NODE_2_SSH": A}
    answer(smi(**change), destination=A)

    assert read_gpus(one_host, tmp_path) == found


@pytest.mark.parametrize(
    ("output", "status"), [("", 127), ("0, NVIDIA B200\n", 0)], ids=["no-nvidia-smi", "no-bus"]
)
def test_nvidia_smi_without_gpu_rows_gives_no_product_or_nvlink(
    env, tmp_path, answer, output, status
):
    one_host = env | {"NARWHAL_NODE_2_SSH": A}
    answer(output, destination=A, returncode=status)

    assert read_gpus(one_host, tmp_path) == ("", False)


def test_nvidia_smi_gives_no_nvlink_between_two_hosts(env, tmp_path, answer, smi):
    answer(smi(), destination=A)
    answer(smi(), destination=B)

    assert read_gpus(env, tmp_path) == ("NVIDIA B200", False)


class ProbeShell:
    """Shell that answers discover's probe of a host with eight B200 GPUs and no HCA."""

    def run(self, host, stage, operation, script, **_):
        """Observation of the host."""
        return json.dumps(observed(f"10.0.0.{host.id[-1]}", gpus=8, product="NVIDIA B200"))


@pytest.mark.parametrize(
    "change",
    [{}, {"NARWHAL_GPUS_PER_ENGINE": "2"}, {"NARWHAL_NODE_1_GPU_IDS": "4,5"}],
    ids=["shared", "gpus-per-engine", "fleet-gpu-ids"],
)
@pytest.mark.parametrize("node_2", [A, B], ids=["one-host", "two-hosts"])
def test_nvidia_smi_gives_the_gpus_and_transport_that_discover_derives_without_an_hca(
    env, tmp_path, answer, smi, change, node_2
):
    env = env | {"NARWHAL_NODE_2_SSH": node_2} | change
    hosts = derive_hosts(env)
    for host in hosts:
        answer(smi(), destination=env[host.ssh_env])

    found = nvidia_smi_topology(env, SSH(env, tmp_path / "logs"), hosts)

    derived = derive_topology(env, hosts, ProbeShell()).values
    priced = ("NARWHAL_TRANSFER_TRANSPORT", "NARWHAL_NODE_1_GPU_IDS", "NARWHAL_NODE_2_GPU_IDS")
    assert {name: found.values.get(name) for name in priced} == {
        name: derived.get(name) for name in priced
    }


@pytest.mark.parametrize(
    ("change", "transport"),
    [
        ({}, "ucx_tcp"),
        ({"NARWHAL_TRANSFER_TRANSPORT": "ucx_rdma"}, None),
        ({"NARWHAL_NODE_2_TRANSFER_TRANSPORT": "ucx_rdma"}, None),
    ],
    ids=["unset", "fleet", "one-engine"],
)
def test_nvidia_smi_prices_an_unset_transport_between_hosts_as_ucx_tcp_when_the_read_fails(
    env, tmp_path, answer, change, transport
):
    env |= change
    answer("", destination=A, returncode=127)
    answer("", destination=B, returncode=127)

    found = nvidia_smi_topology(env, SSH(env, tmp_path / "logs"), derive_hosts(env))

    assert found.values == ({} if transport is None else {"NARWHAL_TRANSFER_TRANSPORT": transport})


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


@pytest.mark.parametrize("removed", [False, True], ids=["held", "removed"])
def test_the_role_files_hold_while_the_host_keeps_each_of_them(tmp_path, removed):
    recorded = {"host": "host-a", "files": ["runs/deployment/env/.env.router"]}
    env_file = tmp_path / remote_dir(RUN_ID) / "runs/deployment/env/.env.router"
    env_file.parent.mkdir(parents=True)
    env_file.write_text("ROLE=router\n")
    if removed:
        env_file.unlink()
    shell = SimpleNamespace(
        run=lambda host, stage, operation, script: (
            subprocess.run(
                ["sh", "-c", script], cwd=tmp_path, capture_output=True, text=True, check=True
            ).stdout
        )
    )
    deployment = SimpleNamespace(
        run_id=lambda: RUN_ID,
        live_ssh=lambda instance: shell,
        host=lambda identifier: identifier,
    )

    found = Engines(deployment).role_files_now("host-a", recorded)  # type: ignore[arg-type]

    assert found == (None if removed else recorded)


ROLE_ENV_FILE = "runs/deployment/env/.env.engine-1"


class RolesRun:
    """Runs of the stages up to roles, with the live role file check reading one home per host."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.home = directory / "home"
        self.failing: set[str] = set()
        self.ran: list[str] = []

    def copied(self, host: str) -> Path:
        """Role environment file that roles copied to a host."""
        run_id = run_record.read(self.directory / "run")["run_id"]
        return self.home / host / remote_dir(run_id) / ROLE_ENV_FILE

    def __call__(self, env, *, fail=()):
        """Stages that ran and the recorded stages after a run until roles."""
        self.failing = set(fail)
        deployment = Deployment(self.directory / "run", env)
        deployment.announce = lambda line: None
        deployment.live_ssh = lambda instance="": SimpleNamespace(  # type: ignore[method-assign]
            run=self._host_shell
        )
        runner = deployment.runner()
        runner.actions = {
            "access": lambda context: None,
            "images": lambda context: Outcome(
                {"host_images": {"host": context.instance, "images": {}}}
            ),
            "model": lambda context: Outcome({"staged_model": {"hosts": {}}}),
            "discover": lambda context: Outcome({"topology": {}}),
            "roles": self._roles,
        }
        held = {"host_images": lambda instance, recorded: recorded}
        held["staged_model"] = held["host_images"]
        runner.probes.update(held)
        inputs = {
            name: Input.value(None, "test")
            for name, fact in runner.graph.facts.items()
            if fact.kind == INPUT
        }
        self.ran = []
        with contextlib.suppress(StageFailed):
            runner.run(inputs, until="roles")
        return sorted(self.ran), run_record.read(self.directory / "run")["stages"]

    def _host_shell(self, host, stage, operation, script):
        (self.home / host.id).mkdir(parents=True, exist_ok=True)
        return subprocess.run(
            ["sh", "-c", script],
            cwd=self.home / host.id,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def _roles(self, context):
        self.ran.append(context.instance)
        if context.instance in self.failing:
            raise ValueError(f"{context.instance}: the copy failed")
        copied = self.home / context.instance / remote_dir(context.run_id) / ROLE_ENV_FILE
        copied.parent.mkdir(parents=True, exist_ok=True)
        copied.write_text("ROLE=engine-1\n")
        return Outcome({"role_files": {"host": context.instance, "files": [ROLE_ENV_FILE]}})


@pytest.fixture
def roles_run(tmp_path):
    """Runs of the stages up to roles in a run directory of the test."""
    return RolesRun(tmp_path)


def test_roles_runs_again_after_it_failed_on_the_engine_1_host(env, roles_run):
    _, stages = roles_run(env, fail={"node-1"})
    assert stages["roles[node-1]"]["status"] == "failed"
    assert stages["roles[node-2]"]["status"] == "passed"

    ran, stages = roles_run(env)

    assert ran == ["node-1"]
    assert {stages[f"roles[{host}]"]["status"] for host in ("node-1", "node-2")} == {"passed"}


def test_roles_runs_on_the_new_host_of_engine_1(env, roles_run):
    roles_run(env)
    moved = {**env, "NARWHAL_NODE_1_SSH": "deploy@host-c"}

    ran, stages = roles_run(moved)

    assert ran == ["node-3"]
    assert stages["roles[node-3]"]["status"] == "passed"
    assert stages["roles[node-2]"]["status"] == "passed"


def test_roles_runs_again_on_the_host_that_lost_a_role_file(env, roles_run):
    roles_run(env)
    roles_run.copied("node-2").unlink()

    ran, _ = roles_run(env)

    assert ran == ["node-2"]
    assert roles_run.copied("node-2").is_file()


def test_roles_runs_again_on_the_host_that_lost_its_run_directory(env, roles_run):
    roles_run(env)
    shutil.rmtree(roles_run.copied("node-1").parents[3])

    ran, _ = roles_run(env)

    assert ran == ["node-1"]


def test_roles_runs_again_on_every_host_after_an_upgrade_from_a_record_without_role_files(
    env, roles_run
):
    roles_run(env)
    record = run_record.read(roles_run.directory / "run")
    for host in ("node-1", "node-2"):
        entry = record["stages"][f"roles[{host}]"]
        del entry["products"]["role_files"]
        entry["observed_at"].pop("role_files", None)
        entry["definition"] = "sha256:" + "0" * 64
    run_record.write(roles_run.directory / "run", record)

    ran, stages = roles_run(env)

    assert ran == ["node-1", "node-2"]
    assert stages["roles[node-1]"]["reasons"] == ["the stage definition changed"]


def measured(directory, env):
    """SSH fleet runner with fake stages."""
    deployment = Deployment(directory, env)
    deployment.recorded_fabric = lambda: SimpleNamespace(  # type: ignore[assignment]
        edges=lambda: [
            SimpleNamespace(name=f"from-{host.id}", source=host)
            for host in deployment.hosts()
            if any(role.startswith("engine-") for role in host.roles)
        ]
    )
    runner = deployment.runner()

    def act(context):
        if context.stage == "cache-groups":
            group = {"roles": deployment.engines(), "representative": "engine-1"}
            (context.directory / cache_groups.EVIDENCE).write_text(json.dumps({"groups": [group]}))
        produced = runner.graph.stages[context.stage].produces
        return Outcome({fact: {"host": context.instance} for fact in produced})

    runner.actions = dict.fromkeys(runner.graph.stages, act)
    runner.probes = dict.fromkeys(runner.probes, lambda instance, recorded: recorded)
    inputs = {
        name: Input.value(None, "test")
        for name, fact in runner.graph.facts.items()
        if fact.kind == INPUT
    }
    return runner, inputs


@pytest.mark.parametrize("change", ["gained", "lost"])
def test_plan_lists_the_stages_of_a_fleet_that_changed_by_an_engine(env, tmp_path, change):
    larger = {
        **env,
        "NARWHAL_NODE_3_SSH": "deploy@host-b",
        "NARWHAL_NODE_3_ENGINE_PORT": "8003",
        "NARWHAL_NODE_3_KV_SIDE_CHANNEL_PORT": "5603",
        "NARWHAL_NODE_3_ATTEST_PORT": "9003",
        "NARWHAL_NODE_3_UCX_TCP_PORT_RANGE": "20200-20299",
    }
    before, after = (env, larger) if change == "gained" else (larger, env)
    runner, inputs = measured(tmp_path / "run", before)
    runner.run(inputs, until="fabric-edge")

    runner, inputs = measured(tmp_path / "run", after)
    planned = {item.key for item in runner.plan(inputs, until="fabric-edge").decisions}

    assert ("engine-start[engine-3]" in planned) is (change == "gained")
    assert {"fabric-edge[from-node-1]", "fabric-edge[from-node-2]"} <= planned
