"""Tests for the stage environment of a fleet on Kubernetes and its model volume policy."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment.spec import fleet_env
from narwhal.deployment.spec.fleet_env import VolumePolicy

ALL_SOURCES = ("persistentVolumeClaim", "hostPath", "nfs", "csi")
DEFAULT_POLICY = VolumePolicy()


@pytest.fixture
def spec_env(kubernetes_fleet, edit):
    """Function that derives the environment of the Kubernetes fleet with edits."""

    def derive(settings=(), policy=DEFAULT_POLICY, **options):
        fleet = edit(kubernetes_fleet, {"metadata.uid": "uid-1", **dict(settings)})
        return fleet_env.spec_env(fleet, state_claim="state", policy=policy, **options)

    return derive


def test_spec_env_gives_the_cluster_and_model_variables_of_a_fleet(spec_env):
    env = spec_env()

    assert env["NARWHAL_KUBERNETES_NAMESPACE"] == "inference"
    assert env["NARWHAL_KUBERNETES_FLEET_UID"] == "uid-1"
    assert env["NARWHAL_KUBERNETES_STATE_CLAIM"] == "state"
    assert env["NARWHAL_ENGINE_MODEL_NAME"] == "test-model"
    assert json.loads(env["NARWHAL_KUBERNETES_MODEL_VOLUME"]) == {
        "persistentVolumeClaim": {"claimName": "models", "readOnly": True}
    }
    assert env["NARWHAL_CALIBRATION_SAMPLES"] == "10"


def test_spec_env_gives_each_engine_its_ports_and_service_urls(spec_env):
    env = spec_env(
        {
            "spec.engines.ports": {"attestation": 9100},
            "spec.engines.nodes": [{"node": "n1", "ports": {"engine": 7001}}, {"node": "n2"}],
        }
    )

    assert env["NARWHAL_ATTEST_PORT"] == "9100"
    assert "NARWHAL_NODE_1_ATTEST_PORT" not in env
    assert env["NARWHAL_NODE_1_KUBERNETES_NODE"] == "n1"
    assert env["NARWHAL_NODE_1_URL"] == "http://engine-1.engines.inference.svc:7001"
    assert env["NARWHAL_NODE_2_URL"] == "http://engine-2.engines.inference.svc:8002"
    assert env["NARWHAL_NODE_2_ATTESTATION_URL"] == (
        "http://engine-2.engines.inference.svc:9100/v1/attestation"
    )
    assert env["NARWHAL_NODE_2_UCX_TCP_PORT_RANGE"] == "20100-20199"


def test_spec_env_gives_the_kubernetes_settings_as_canonical_json(spec_env):
    env = spec_env(
        {
            "spec.engines.model.file": "w/model.gguf",
            "spec.engines.model.fetch": {
                "source": "s3://bucket/p",
                "region": "eu-1",
                "tokenSecret": {"name": "s", "key": "k"},
            },
            "spec.engines.apiKeySecret": {"name": "a", "key": "b"},
            "spec.engines.nodeSelector": {"pool": "gpu"},
            "spec.engines.tolerations": [{"key": "k", "operator": "Exists"}],
            "spec.engines.resources": {"gpu": "example.com/gpu"},
            "spec.routers": {"args": ["--lease-ttl", "6"]},
            "spec.controlTokenSecret": {"name": "c", "key": "t"},
            "spec.haproxy": {"replicas": 1},
            "spec.timeouts.stages.discover": 5,
            "spec.calibration.inputTokens": [1, 2],
            "spec.serving.prefillOnDecode": True,
        }
    )

    assert env["NARWHAL_MODEL_PATH"] == "/model/w/model.gguf"
    assert env["NARWHAL_PROFILE_PREFILL_ON_DECODE"] == "true"
    assert env["NARWHAL_MODEL_SOURCE_REGION"] == "eu-1"
    assert env["NARWHAL_KUBERNETES_MODEL_TOKEN_SECRET"] == "s/k"
    assert env["NARWHAL_KUBERNETES_API_KEY_SECRET"] == "a/b"
    assert env["NARWHAL_KUBERNETES_CONTROL_TOKEN_SECRET"] == "c/t"
    assert env["NARWHAL_KUBERNETES_NODE_SELECTOR"] == '{"pool":"gpu"}'
    assert env["NARWHAL_KUBERNETES_TOLERATIONS"] == '[{"key":"k","operator":"Exists"}]'
    assert env["NARWHAL_KUBERNETES_GPU_RESOURCE"] == "example.com/gpu"
    assert env["NARWHAL_KUBERNETES_ROUTERS"] == '{"args":["--lease-ttl","6"]}'
    assert env["NARWHAL_KUBERNETES_HAPROXY"] == '{"clusterDomain":"cluster.local","replicas":1}'
    assert env["NARWHAL_STAGE_DISCOVER_TIMEOUT_SECONDS"] == "5"
    assert env["NARWHAL_CALIBRATION_INPUT_TOKENS"] == "1,2"


@pytest.mark.parametrize(
    ("settings", "cause"),
    [
        ({"metadata.name": "other"}, "named fleet"),
        (
            {"spec.engines.launch": [{"name": "NARWHAL_ENGINE_IMAGE", "value": "x"}]},
            "engines.launch: the fleet sets or refuses NARWHAL_ENGINE_IMAGE",
        ),
        (
            {"spec.engines.launch": [{"name": "NARWHAL_NODE_1_MEDIA_DOMAINS", "value": "[]"}]},
            "refuses NARWHAL_NODE_1_MEDIA_DOMAINS",
        ),
        ({"spec.engines.launch": [{"name": "OTHER", "value": "x"}]}, "refuses OTHER"),
        (
            {
                "spec.engines.apiKeySecret": {"name": "s", "key": "k"},
                "spec.controlTokenSecret": {"name": "s", "key": "k"},
            },
            "controlTokenSecret must not name the Secret and key of engines.apiKeySecret",
        ),
        ({"spec.engines.model.name": "a\x01"}, "a control character reaches"),
        (
            {
                "spec.engines.gpusPerEngine": 2,
                "spec.engines.launch": [{"name": "NARWHAL_GPU_IDS", "value": "0,1,2"}],
            },
            "names 3 GPUs and spec.engines.gpusPerEngine is 2",
        ),
        ({"spec.routers.args": ["--lease-safety-margin", "3"]}, "--lease-safety-margin 3 exceeds"),
    ],
    ids=[
        "name",
        "launch-refused",
        "launch-media-domains",
        "launch-pattern",
        "shared-secret",
        "control",
        "gpu-ids",
        "margin",
    ],
)
def test_spec_env_refuses_a_fleet_value_the_controller_refuses(spec_env, settings, cause):
    with pytest.raises(ValueError, match=cause):
        spec_env(settings, picker_margin=2.0)


@pytest.mark.parametrize(
    ("volume", "policy"),
    [
        ({"hostPath": {"path": "/data/models"}}, VolumePolicy(ALL_SOURCES, ("/data",))),
        (
            {"nfs": {"server": "nfs.example", "path": "/exports/models/m"}},
            VolumePolicy(
                ALL_SOURCES, nfs_servers=("nfs.example",), nfs_path_prefixes=("/exports",)
            ),
        ),
        (
            {"csi": {"driver": "csi.example"}},
            VolumePolicy(ALL_SOURCES, csi_drivers=("csi.example",)),
        ),
    ],
    ids=["host-path", "nfs", "csi"],
)
def test_check_model_volume_accepts_a_source_the_policy_allows(
    kubernetes_fleet, edit, volume, policy
):
    fleet_env.check_model_volume(
        edit(kubernetes_fleet, {"spec.engines.modelVolume": volume}), policy
    )


def test_spec_env_mounts_a_host_path_as_a_directory(spec_env):
    env = spec_env(
        {"spec.engines.modelVolume": {"hostPath": {"path": "/data/m"}}},
        policy=VolumePolicy(ALL_SOURCES, ("/data",)),
    )

    assert json.loads(env["NARWHAL_KUBERNETES_MODEL_VOLUME"]) == {
        "hostPath": {"path": "/data/m", "type": "Directory"}
    }


STATE = (("10.0.0.5", "/srv/state"),)


@pytest.mark.parametrize(
    ("volume", "policy", "cause"),
    [
        ({}, VolumePolicy(), "set exactly one of"),
        ({"hostPath": {"path": "/data"}}, VolumePolicy(), "allows only persistentVolumeClaim"),
        ({"hostPath": {"path": "/data/../etc"}}, VolumePolicy(ALL_SOURCES), "not a normalized"),
        (
            {"hostPath": {"path": "/var/lib/kubelet/x"}},
            VolumePolicy(ALL_SOURCES),
            "lies in /var/lib/kubelet, a system",
        ),
        ({"hostPath": {"path": "/root/models"}}, VolumePolicy(ALL_SOURCES), "lies in /root, a"),
        ({"hostPath": {"path": "/data"}}, VolumePolicy(ALL_SOURCES), "hostPath is off"),
        ({"hostPath": {"path": "/datax"}}, VolumePolicy(ALL_SOURCES, ("/data",)), "outside"),
        (
            {"nfs": {"server": "x", "path": "/m"}},
            VolumePolicy(ALL_SOURCES),
            "not in modelNfsServers",
        ),
        (
            {"nfs": {"server": "x", "path": "m"}},
            VolumePolicy(ALL_SOURCES, nfs_servers=("x",)),
            "nfs.path: 'm' is not a normalized",
        ),
        (
            {"nfs": {"server": "x", "path": "/m"}},
            VolumePolicy(ALL_SOURCES, nfs_servers=("x",)),
            "off",
        ),
        (
            {"nfs": {"server": "x", "path": "/other"}},
            VolumePolicy(ALL_SOURCES, nfs_servers=("x",), nfs_path_prefixes=("/m",)),
            "outside modelNfsPathPrefixes",
        ),
        (
            {"nfs": {"server": "10.0.0.5", "path": "/srv/state/models"}},
            VolumePolicy(ALL_SOURCES, (), ("10.0.0.5",), (), ("/srv",), STATE),
            "the export behind the state volume",
        ),
        ({"csi": {"driver": "d"}}, VolumePolicy(ALL_SOURCES), "not in modelCsiDrivers"),
        (
            {"csi": {"driver": "d", "volumeAttributes": {"server": "s", "share": "/a/../b"}}},
            VolumePolicy(ALL_SOURCES, csi_drivers=("d",)),
            "share and subDir must hold no",
        ),
        (
            {
                "csi": {
                    "driver": "d",
                    "volumeAttributes": {"server": "10.0.0.5", "share": "/srv", "subDir": "state"},
                }
            },
            VolumePolicy(ALL_SOURCES, csi_drivers=("d",), state_exports=STATE),
            "the export behind the state volume",
        ),
    ],
    ids=[
        "no-source",
        "source-not-allowed",
        "host-path-dot-segment",
        "host-path-system",
        "host-path-root",
        "host-path-off",
        "host-path-outside",
        "nfs-server",
        "nfs-relative",
        "nfs-off",
        "nfs-outside",
        "nfs-state-export",
        "csi-driver",
        "csi-dot-segment",
        "csi-state-export",
    ],
)
def test_check_model_volume_refuses_a_source_the_policy_refuses(
    kubernetes_fleet, edit, volume, policy, cause
):
    fleet = edit(kubernetes_fleet, {"spec.engines.modelVolume": volume})

    with pytest.raises(ValueError, match=cause):
        fleet_env.check_model_volume(fleet, policy)


@pytest.mark.parametrize(
    ("values", "cause"),
    [
        ({"modelVolumeSources": ["gitRepo"]}, "gitRepo is no model volume source"),
        ({"modelHostPathPrefixes": ["data"]}, "modelHostPathPrefixes: 'data'"),
        ({"modelNfsPathPrefixes": ["/a/./b"]}, "modelNfsPathPrefixes: '/a/./b'"),
    ],
)
def test_volume_policy_refuses_chart_values_it_cannot_apply(values, cause):
    with pytest.raises(ValueError, match=cause):
        VolumePolicy.from_values(values)


def test_volume_policy_from_values_reads_the_chart_values_with_its_defaults():
    assert VolumePolicy.from_values({}) == VolumePolicy()
    assert VolumePolicy.from_values(
        {"modelVolumeSources": ["nfs"], "stateExports": [["s", "/p"]]}
    ) == VolumePolicy(("nfs",), state_exports=(("s", "/p"),))


MOUNTS = (
    "22 1 0:21 / /proc rw - proc proc rw\n"
    "40 1 0:40 / /state rw,relatime - nfs4 [2001:db8::5]:/export\\040one rw,addr=2001:db8::5\n"
    "41 1 0:41 /sub /state rw,relatime shared:1 - nfs NAS.example:/export rw,addr=10.0.0.5\n"
    "42 1 0:42 / /local rw - ext4 /dev/sda1 rw\n"
)


@pytest.mark.parametrize(
    ("mount_point", "exports"),
    [
        (
            "/state",
            (
                ("10.0.0.5", "/export"),
                ("10.0.0.5", "/export/sub"),
                ("nas.example", "/export"),
                ("nas.example", "/export/sub"),
            ),
        ),
        ("/local", ()),
        ("/missing", ()),
    ],
    ids=["nfs-later-mount-wins", "not-nfs", "no-mount"],
)
def test_state_exports_names_the_nfs_export_behind_a_mount(mount_point, exports):
    assert fleet_env.state_exports(MOUNTS, mount_point) == exports


def test_state_exports_decodes_an_ipv6_server_and_an_escaped_path():
    line = MOUNTS.splitlines()[1]

    assert fleet_env.state_exports(line, "/state") == (("2001:db8::5", "/export one"),)


@pytest.mark.parametrize(
    ("name", "fact"),
    [
        ("NARWHAL_KUBERNETES_NAMESPACE", "cluster"),
        ("NARWHAL_KUBERNETES_MODEL_TOKEN_SECRET", None),
        ("NARWHAL_NODE_2_RDMA_GID_INDEX", "fabric_test"),
        ("NARWHAL_FLEET_SETTINGS", "slo"),
        ("NARWHAL_PROFILE_PREFILL_ON_DECODE", "profiling"),
        ("NARWHAL_MEDIA_DOMAINS", "discovery"),
        ("NARWHAL_STAGE_DISCOVER_TIMEOUT_SECONDS", None),
        ("NARWHAL_GPU_IDS", "discovery"),
    ],
)
def test_variable_fact_files_each_variable_under_its_input(name, fact):
    assert fleet_env.variable_fact(name) == fact


def test_variable_fact_refuses_a_name_that_is_no_variable_of_a_fleet():
    with pytest.raises(ValueError, match="PATH is no variable"):
        fleet_env.variable_fact("PATH")


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("set NARWHAL_ENGINE_IMAGE", "set spec.engines.image"),
        ("set NARWHAL_NODE_3_ENGINE_PORT", "set spec.engines.nodes[2].ports.engine"),
        ("set NARWHAL_RDMA_ROCE_MODE", "set spec.engines.rdma.roceMode"),
        ("set NARWHAL_KUBERNETES_NODE", "set spec.engines.nodes[].node"),
        ("set NARWHAL_GPU_IDS", "set the spec.engines.launch entry NARWHAL_GPU_IDS"),
        ("set NARWHAL_KUBECTL", "set NARWHAL_KUBECTL"),
        (
            "NARWHAL_FABRIC_INTERFACE or NARWHAL_NODE_2_FABRIC_INTERFACE is wrong",
            "spec.engines.nodes[1].fabricInterface is wrong",
        ),
        (
            "NARWHAL_GPU_IDS or NARWHAL_NODE_2_GPU_IDS; NARWHAL_TTFT_S",
            "the spec.engines.launch entry NARWHAL_GPU_IDS or NARWHAL_NODE_2_GPU_IDS; "
            "NARWHAL_TTFT_S",
        ),
        ("NARWHAL_ENGINE_IMAGE or NARWHAL_NODE_1_ENGINE_IMAGE", None),
        ("the spec.engines.launch entry NARWHAL_GPU_IDS", None),
    ],
)
def test_fleet_terms_names_the_field_of_each_variable_a_message_names(message, expected):
    assert fleet_env.fleet_terms(message) == (expected or message)


def test_node_ports_takes_the_engine_own_ports_then_the_fleet_ports_then_the_defaults():
    engines = {"ports": {"attestation": 9100}, "nodes": [{"node": "a", "ports": {"engine": 7001}}]}

    assert fleet_env.node_ports(engines, 1) == {
        "engine": 7001,
        "attestation": 9100,
        "sideChannel": 5601,
        "nccl": 5701,
        "ucxTcpPortRange": "20000-20099",
    }
    assert fleet_env.node_ports(engines, 2)["engine"] == 8002


@pytest.mark.parametrize(
    ("path", "result"),
    [
        ("/data/models", True),
        ("data", False),
        ("/data/", False),
        ("/a/./b", False),
        ("/a/..", False),
    ],
)
def test_normalized_holds_for_a_clean_absolute_path(path, result):
    assert fleet_env.normalized(path) is result


def test_stage_timeout_env_names_the_variable_of_a_stage():
    assert (
        fleet_env.stage_timeout_env("engine-check") == "NARWHAL_STAGE_ENGINE_CHECK_TIMEOUT_SECONDS"
    )
