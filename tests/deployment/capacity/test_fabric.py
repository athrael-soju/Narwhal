"""Tests for fabric loading, handoff measurement and edge qualification."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from narwhal.deployment.capacity.fabric import (
    BelowBudget,
    FabricFailure,
    Rdma,
    group_budget,
    inputs,
    load,
    measure,
    measure_handoffs,
    qualify,
    rdma_input,
)
from narwhal.deployment.spec.role_env import write_environment
from tests.deployment.capacity.conftest import (
    ADDRESS,
    MODEL,
    REQUIRED_GBPS,
    WORKLOAD_ENV,
    budget_inputs,
    files,
    iperf,
    other,
    perftest,
    probe,
    transfer,
)

MANIFEST = {"remote_dir": "Narwhal-deploy/run"}
TWO_HOSTS = {"node-1": ["engine-1"], "node-2": ["engine-2"]}
EDGE = "fabric-edge/node-1-to-node-2/engine-1-to-engine-2"


def loaded(package):
    """Fabric loaded from a package."""
    return load(package.hosts, MANIFEST, package.run, package.env, package.groups)


@pytest.fixture
def fabric_of(make_package, shell):
    """Builder of a loaded fabric whose shell answers the budget inputs."""

    def build(placement=TWO_HOSTS, **options):
        package = make_package(placement, **options)
        shell.answer("budget inputs", budget_inputs(package))
        return loaded(package)

    return build


@pytest.fixture
def rdma(shell):
    """Fake shell that answers RDMA probes and an ib_write_bw sample of 97 Gbit/s."""
    shell.answer("tools and route", lambda host: probe(host, tool="ib_write_bw 6.10", rdma={}))
    shell.answer("ib_write_bw client", perftest(97.0))
    return shell


def test_inputs_returns_the_workload_and_the_test_port():
    workload, port = inputs(WORKLOAD_ENV)

    assert (workload.prompt_tokens, workload.headroom, port) == (1024, 1.25, 5201)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        pytest.param({"NARWHAL_FABRIC_BURST": ""}, "NARWHAL_FABRIC_BURST", id="unset"),
        pytest.param({"NARWHAL_FABRIC_BURST": "1.5"}, "NARWHAL_FABRIC_BURST", id="not-integer"),
        pytest.param({"NARWHAL_FABRIC_HEADROOM": "x"}, "NARWHAL_FABRIC_HEADROOM", id="nan"),
        pytest.param({"NARWHAL_FABRIC_HEADROOM": "0.9"}, "fabric workload", id="low-headroom"),
        pytest.param({"NARWHAL_FABRIC_TEST_PORT": "70000"}, "NARWHAL_FABRIC_TEST_PORT", id="port"),
    ],
)
def test_inputs_refuses_an_invalid_deployment_input(change, match):
    with pytest.raises(ValueError, match=match):
        inputs(WORKLOAD_ENV | change)


def test_rdma_input_prefers_the_engines_own_value_to_the_fleet_value():
    env = {
        "NARWHAL_RDMA_GID_INDEX": "3",
        "NARWHAL_RDMA_ROCE_MODE": "v2",
        "NARWHAL_NODE_2_RDMA_ROCE_MODE": "infiniband",
    }

    assert rdma_input(env, "engine-2", "mlx5_0:1") == Rdma("mlx5_0", 1, 3, "infiniband")


@pytest.mark.parametrize(
    ("env", "net", "match"),
    [
        pytest.param({}, "mlx5_0", "device:port", id="no-port"),
        pytest.param({"NARWHAL_RDMA_ROCE_MODE": "v2"}, "mlx5_0:1", "GID_INDEX", id="no-gid"),
        pytest.param({"NARWHAL_RDMA_GID_INDEX": "3"}, "mlx5_0:1", "ROCE_MODE", id="no-mode"),
    ],
)
def test_rdma_input_refuses_an_incomplete_rdma_selection(env, net, match):
    with pytest.raises(ValueError, match=match):
        rdma_input(env, "engine-1", net)


def test_load_reads_one_sample_per_direction_for_engines_behind_one_endpoint(make_package):
    package = make_package({"node-1": ["engine-1", "engine-2"], "node-2": ["engine-3"]})

    edges = loaded(package).edges()

    assert [(edge.name, [s.source_roles for s in edge.samples]) for edge in edges] == [
        ("node-1-to-node-2", [("engine-1", "engine-2")]),
        ("node-2-to-node-1", [("engine-3",)]),
    ]


def unaddressed(package):
    """Rewrite the environment of engine-1 without its fabric address."""
    path = package.run / "node-1" / ".env.engine-1"
    path.unlink()
    write_environment(path, {"NARWHAL_FABRIC_INTERFACE": "eth1"})


def rewrite(package, path, **changes):
    """Change fields of a JSON file of the package."""
    target = package.run.parent / path
    target.write_text(json.dumps(json.loads(target.read_text()) | changes))


@pytest.mark.parametrize(
    ("damage", "match"),
    [
        pytest.param(unaddressed, "engine-1: .*fabric address", id="no-address"),
        pytest.param(
            lambda p: rewrite(
                p,
                "run/node-1/engine-launch.engine-1.json",
                transfer={"transport": "ucx_tcp", "net_devices": "eth0"},
            ),
            "engine-1: KV leaves through transfer.net_devices eth0",
            id="other-interface",
        ),
        pytest.param(
            lambda p: rewrite(p, "cache-groups.json", schema_version=2), "--groups", id="version"
        ),
        pytest.param(
            lambda p: rewrite(p, "cache-groups.json", engines={}), "but the package", id="roles"
        ),
        pytest.param(
            lambda p: rewrite(p, "run/node-1/engine-launch.engine-1.json", accelerator="gpu-b"),
            "engine-1: .*another launch record",
            id="other-launch",
        ),
        pytest.param(
            lambda p: (p.run.parent / "sources/engine-1.json").write_text("{}"),
            "engine-1: .*changed after the groups",
            id="changed-layout",
        ),
    ],
)
def test_load_refuses_a_package_that_differs_from_its_groups(make_package, damage, match):
    package = make_package(TWO_HOSTS)
    damage(package)

    with pytest.raises(ValueError, match=match):
        loaded(package)


def test_load_refuses_tcp_engines_of_different_tp_sizes_behind_one_endpoint(make_package):
    package = make_package(
        {"node-1": ["engine-1", "engine-2"], "node-2": ["engine-3"]}, tp={"engine-2": 2}
    )

    with pytest.raises(ValueError, match="node-1-to-node-2: engine-1, engine-2 share"):
        loaded(package)


def test_edges_refuses_a_sample_between_two_transports(fabric_of):
    fabric = fabric_of()
    engine = fabric.engines["engine-2"]
    other = replace(engine, endpoint=replace(engine.endpoint, transport="ucx_rdma"))

    with pytest.raises(ValueError, match="node-1-to-node-2: engine-1 sends KV over ucx_tcp"):
        replace(fabric, engines={**fabric.engines, "engine-2": other}).edges()


def test_the_test_digest_follows_the_test_port_and_the_workload_digest_follows_the_workload(
    fabric_of, workload
):
    fabric = fabric_of()
    moved = replace(fabric, test_port=5202).digests()
    heavier = replace(fabric, workload=replace(workload, headroom=2.0)).digests()

    assert moved["fabric_workload"] == fabric.digests()["fabric_workload"]
    assert moved["fabric_test"] != fabric.digests()["fabric_test"]
    assert heavier["fabric_workload"] != fabric.digests()["fabric_workload"]


def test_qualify_records_every_sample_against_the_budget_of_each_source_role(
    fabric_of, shell, tmp_path
):
    fabric = fabric_of({"node-1": ["engine-1", "engine-2"], "node-2": ["engine-3"]})

    summary = qualify(fabric, shell, tmp_path)

    assert summary["budgets"]["engine-1"]["roles"] == ["engine-1", "engine-2", "engine-3"]
    assert summary["budgets"]["engine-1"]["required_gbps"] == pytest.approx(REQUIRED_GBPS)
    assert [(row["edge"], sorted(row["roles"]), row["reused"]) for row in summary["edges"]] == [
        ("node-1-to-node-2", ["engine-1", "engine-2"], False),
        ("node-2-to-node-1", ["engine-3"], False),
    ]
    assert json.loads((tmp_path / "fabric.json").read_text()) == summary
    sample = tmp_path / "fabric-edge/node-1-to-node-2/engine-1-to-engine-3"
    for role in ("engine-1", "engine-2"):
        assert json.loads((sample / f"{role}.evidence.json").read_text())["passed"] is True
    budget = json.loads((tmp_path / "fabric-budget/engine-1/budget.json").read_text())
    assert budget["cache_group"] == ["engine-1", "engine-2", "engine-3"]
    assert (tmp_path / "fabric-budget/engine-1/cache-layout.json").is_file()


def test_qualify_reports_no_edges_for_engines_on_one_host(fabric_of, shell, tmp_path, capsys):
    summary = qualify(fabric_of({"node-1": ["engine-1", "engine-2"]}), shell, tmp_path)

    assert summary["edges"] == []
    assert "No directed host edges" in capsys.readouterr().out


def test_qualify_stops_at_a_sample_below_the_budget_and_keeps_its_evidence(
    fabric_of, shell, tmp_path
):
    shell.answer("iperf3 client", iperf(0.5, "10.0.0.1", "10.0.0.2"))

    with pytest.raises(BelowBudget, match="node-1-to-node-2 engine-1-to-engine-2") as caught:
        qualify(fabric_of(), shell, tmp_path)

    assert caught.value.context["role"] == "engine-1"
    assert caught.value.context["measured_gbps"] == pytest.approx(0.5)
    summary = json.loads((tmp_path / "fabric.json").read_text())
    assert summary["edges"][0]["roles"]["engine-1"]["passed"] is False
    assert (tmp_path / EDGE / "engine-1.evidence.json").is_file()


def test_qualify_reuses_a_retained_sample_whose_link_is_unchanged(fabric_of, shell, tmp_path):
    fabric = fabric_of()
    qualify(fabric, shell, tmp_path / "first")
    shell.operations.clear()

    summary = qualify(fabric, shell, tmp_path / "second", retained=tmp_path / "first")

    assert [row["reused"] for row in summary["edges"]] == [True, True]
    assert not [operation for operation in shell.operations if "client" in operation]
    assert (tmp_path / "second" / EDGE / "engine-1.comparison.json").is_file()


def test_qualify_measures_again_when_the_retained_sample_changed(fabric_of, shell, tmp_path):
    fabric = fabric_of()
    qualify(fabric, shell, tmp_path / "first")
    (tmp_path / "first" / EDGE / "sample.json").write_text(iperf(99.0, "10.0.0.1", "10.0.0.2"))

    summary = qualify(fabric, shell, tmp_path / "second", retained=tmp_path / "first")

    assert [row["reused"] for row in summary["edges"]] == [False, True]


def test_qualify_measures_again_when_a_retained_rate_is_below_the_current_budget(
    fabric_of, shell, tmp_path
):
    fabric = fabric_of()
    qualify(fabric, shell, tmp_path / "first")
    shell.answer("iperf3 client", lambda host: iperf(100.0, ADDRESS[host.id], other(host)))
    heavier = replace(fabric, workload=replace(fabric.workload, headroom=100.0))

    summary = qualify(heavier, shell, tmp_path / "second", retained=tmp_path / "first")

    assert summary["edges"][0]["reused"] is False
    assert summary["edges"][0]["measured_gbps"] == pytest.approx(100.0)
    assert not (tmp_path / "second" / EDGE / "retained").exists()


@pytest.mark.parametrize(
    ("damage", "match"),
    [
        pytest.param(lambda out: out.replace("iperf3 3.16", ""), "no iperf3 version", id="no-tool"),
        pytest.param(
            lambda out: out.replace("narwhal-route", "x"), "no readable route", id="route"
        ),
        pytest.param(
            lambda out: out.replace("narwhal-route [", "narwhal-route [{}, "),
            "no single route",
            id="two-routes",
        ),
        pytest.param(
            lambda out: out.replace('"dev": "eth1"', '"dev": "eth0"'),
            "leaves through eth0",
            id="other-device",
        ),
        pytest.param(
            lambda out: out.replace('"prefsrc": "10.0.0.', '"prefsrc": "10.9.9.'),
            "uses source address 10.9.9.",
            id="other-source",
        ),
        pytest.param(
            lambda out: out.replace('"local": "10.0.0.', '"local": "10.9.9.'),
            "is not an address of eth1",
            id="address-elsewhere",
        ),
    ],
)
def test_qualify_refuses_a_host_whose_tools_or_route_differ(
    fabric_of, shell, tmp_path, damage, match
):
    shell.answer("tools and route", lambda host: damage(probe(host)))

    with pytest.raises(FabricFailure, match=match) as caught:
        qualify(fabric_of(), shell, tmp_path)

    assert caught.value.stage == "fabric-edge"


@pytest.mark.parametrize(
    ("report", "match"),
    [
        pytest.param("{}", "unusable iperf3 sample", id="unusable"),
        pytest.param(iperf(25, "10.0.0.1", "10.0.0.2", streams=2), "stream count", id="streams"),
        pytest.param(iperf(25, "10.0.0.9", "10.0.0.2"), "did not run from", id="other-source"),
        pytest.param(iperf(25, "10.0.0.1", "10.0.0.2", port=5202), "did not run", id="port"),
    ],
)
def test_qualify_refuses_a_tcp_sample_of_other_conditions(
    fabric_of, shell, tmp_path, report, match
):
    shell.answer("iperf3 client", report)

    with pytest.raises(FabricFailure, match=match):
        qualify(fabric_of(), shell, tmp_path)


def test_qualify_binds_an_rdma_sample_to_both_hca_ports_and_gids(fabric_of, rdma, tmp_path):
    summary = qualify(fabric_of(transport="ucx_rdma"), rdma, tmp_path)

    link = json.loads((tmp_path / EDGE / "link.json").read_text())
    assert summary["edges"][0]["measured_gbps"] == pytest.approx(97.0)
    expected = {
        "source_device": "mlx5_0",
        "source_gid": "::ffff:10.0.0.1",
        "destination_gid": "::ffff:10.0.0.2",
        "roce_mode": "v2",
    }
    assert {name: link["test_parameters"][name] for name in expected} == expected
    assert (tmp_path / EDGE / "sample.txt").is_file()


def test_qualify_accepts_an_infiniband_port_whose_gid_has_no_network_device(
    make_package, rdma, tmp_path
):
    package = make_package(TWO_HOSTS, transport="ucx_rdma")
    package.env["NARWHAL_RDMA_ROCE_MODE"] = "infiniband"
    infiniband = {"link": "InfiniBand", "type": "IB/RoCE v1", "ndev": "", "gid": "fe80::1"}
    rdma.answer("budget inputs", budget_inputs(package))
    rdma.answer("tools and route", lambda host: probe(host, tool="perftest", rdma=infiniband))
    rdma.answer("ib_write_bw client", perftest(50.0, link="IB"))

    summary = qualify(loaded(package), rdma, tmp_path)

    assert summary["edges"][0]["measured_gbps"] == pytest.approx(50.0)


@pytest.mark.parametrize(
    ("gid", "match"),
    [
        pytest.param({"state": "1: DOWN"}, "mlx5_0:1 is 1: DOWN", id="down"),
        pytest.param({"link": "InfiniBand"}, "link layer InfiniBand", id="link-layer"),
        pytest.param({"type": "IB/RoCE v1"}, "has type IB/RoCE v1", id="gid-type"),
        pytest.param({"gid": "zz"}, "unreadable", id="unreadable-gid"),
        pytest.param({"gid": "::"}, "unset", id="unset-gid"),
        pytest.param({"ndev": "eth0"}, "belongs to eth0", id="other-device"),
        pytest.param({"gid": "::ffff:10.9.9.9"}, "not the fabric address", id="other-address"),
    ],
)
def test_qualify_refuses_a_gid_entry_that_contradicts_the_rdma_inputs(
    fabric_of, rdma, tmp_path, gid, match
):
    rdma.answer("tools and route", lambda host: probe(host, tool="perftest", rdma=gid))

    with pytest.raises(FabricFailure, match=match):
        qualify(fabric_of(transport="ucx_rdma"), rdma, tmp_path)


@pytest.mark.parametrize(
    ("report", "match"),
    [
        pytest.param(perftest(97.0, device="mlx5_1"), "Device mlx5_1", id="device"),
        pytest.param(perftest(97.0, link="IB"), "Link type IB", id="link-type"),
        pytest.param(perftest(97.0, size=4096), "unusable perftest report", id="size"),
    ],
)
def test_qualify_refuses_an_rdma_report_of_other_conditions(
    fabric_of, rdma, tmp_path, report, match
):
    rdma.answer("ib_write_bw client", report)

    with pytest.raises(FabricFailure, match=match):
        qualify(fabric_of(transport="ucx_rdma"), rdma, tmp_path)


@pytest.mark.parametrize(
    ("reply", "match"),
    [
        pytest.param(
            files({"model-config.json": MODEL, "engine-launch.json": b"{}"}),
            "launch record differs",
            id="other-launch",
        ),
        pytest.param(files({"model-config.json": MODEL}), "no engine-launch.json", id="missing"),
        pytest.param("narwhal-file model-config.json !!\n", "unreadable form", id="corrupt"),
    ],
)
def test_group_budget_refuses_budget_inputs_that_differ_from_the_package(
    fabric_of, shell, tmp_path, reply, match
):
    fabric = fabric_of()
    shell.answer("budget inputs", reply)

    with pytest.raises((FabricFailure, ValueError), match=match):
        group_budget(fabric, shell, fabric.groups[0], tmp_path / "budget")


def test_group_budget_refuses_a_layout_of_another_model(fabric_of, shell, tmp_path):
    fabric = fabric_of()
    launch = fabric.engines["engine-1"].launch.read_bytes()
    shell.answer("budget inputs", files({"model-config.json": b"{}", "engine-launch.json": launch}))

    with pytest.raises(FabricFailure, match="engine-1: runtime cache sizing differs") as caught:
        group_budget(fabric, shell, fabric.groups[0], tmp_path / "budget")

    assert caught.value.stage == "fabric-budget"


def test_an_sglang_budget_keeps_the_transfer_record_it_was_sized_from(fabric_of, shell, tmp_path):
    fabric = fabric_of(backend="sglang")

    result = group_budget(fabric, shell, fabric.groups[0], tmp_path / "budget")

    assert result["layout"] == "measured_transfer"
    assert sorted(path.name for path in (tmp_path / "budget").iterdir()) == [
        "after.prom",
        "before.prom",
        "budget.json",
        "engine-launch.json",
        "model-config.json",
        "transfer.json",
    ]


def test_load_refuses_a_transfer_record_whose_snapshot_changed(make_package):
    package = make_package(TWO_HOSTS, backend="sglang")
    (package.run.parent / "sources/engine-1/after.prom").write_bytes(b"a 3\n")

    with pytest.raises(ValueError, match=r"engine-1: after\.prom"):
        loaded(package)


THREE_HOSTS = {"node-1": ["engine-1"], "node-2": ["engine-2"], "node-3": ["engine-3"]}


def test_measure_handoffs_pairs_each_engine_with_the_next_alike_engine(make_package):
    package = make_package(THREE_HOSTS, backend="sglang")

    _, peers, prompt_tokens = measure_handoffs(package.hosts, MANIFEST, package.run, package.env)

    assert peers == {"engine-1": "engine-2", "engine-2": "engine-3", "engine-3": "engine-1"}
    assert prompt_tokens == 1024


@pytest.mark.parametrize(
    ("options", "env", "match"),
    [
        pytest.param({"tp": {"engine-3": 2}}, {}, "engine-3: its backend", id="no-peer"),
        pytest.param({"backend": "vllm"}, {}, "capture-cache", id="no-measuring-engine"),
        pytest.param({}, {"NARWHAL_FABRIC_PROMPT_TOKENS": "0"}, "PROMPT_TOKENS", id="no-tokens"),
    ],
)
def test_measure_handoffs_refuses_a_package_it_cannot_measure(make_package, options, env, match):
    package = make_package(THREE_HOSTS, **({"backend": "sglang"} | options))

    with pytest.raises(ValueError, match=match):
        measure_handoffs(package.hosts, MANIFEST, package.run, package.env | env)


def measured(**changes):
    """Host output of a transfer measurement."""
    named = {"before.prom": b"a 1\n", "after.prom": b"a 2\n", "transfer.json": transfer()}
    return files(named | changes)


def test_measure_writes_each_engines_handoff_record_and_a_summary(make_package, shell, tmp_path):
    package = make_package(THREE_HOSTS, backend="sglang")
    engines, peers, tokens = measure_handoffs(package.hosts, MANIFEST, package.run, package.env)
    shell.answer("handoffs to", measured())

    summary = measure(engines, peers, tokens, MANIFEST["remote_dir"], shell, tmp_path)

    assert summary["engines"]["engine-3"]["peer"] == "engine-1"
    assert summary["engines"]["engine-1"]["payload_bytes_per_handoff"] == 64_000_000
    assert json.loads((tmp_path / "transfer-measure.json").read_text()) == summary
    assert (tmp_path / "engine-2" / "before.prom").read_bytes() == b"a 1\n"


@pytest.mark.parametrize(
    ("reply", "match"),
    [
        pytest.param(measured(**{"before.prom": b"x"}), "the before.prom", id="other-snapshot"),
        pytest.param(files({"transfer.json": transfer()}), "returned no before.prom", id="missing"),
    ],
)
def test_measure_refuses_a_measurement_that_lacks_its_snapshots(
    make_package, shell, tmp_path, reply, match
):
    package = make_package(THREE_HOSTS, backend="sglang")
    engines, peers, tokens = measure_handoffs(package.hosts, MANIFEST, package.run, package.env)
    shell.answer("handoffs to", reply)

    with pytest.raises(FabricFailure, match=match) as caught:
        measure(engines, peers, tokens, MANIFEST["remote_dir"], shell, tmp_path)

    assert caught.value.stage == "transfer-measure"
    assert json.loads((tmp_path / "transfer-measure.json").read_text())["engines"] == {}
