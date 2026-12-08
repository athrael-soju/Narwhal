"""Tests for the router pair, HAProxy, the published ConfigMaps and pruning."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import random
import sys

import pytest

from narwhal.deployment import credential_files as credential_files_module
from narwhal.deployment.kubernetes import objects

from .conftest import credential_files, secret_variables

FLEET_FILE = "deploy/r/fleet/fleet.json"
FILES = {"fleet.json": b'{"serving": {"graceful_timeout_s": 30}}', "profiles.json": b"{}"}


def settings(**change) -> objects.Routers:
    """Router settings with the given changes."""
    return dataclasses.replace(objects.Routers(FLEET_FILE, dict(FILES)), **change)


def statefulset(documents: list[dict]) -> dict:
    """StatefulSet among the documents."""
    return next(document for document in documents if document["kind"] == "StatefulSet")


def router(documents: list[dict]) -> dict:
    """Router container of the StatefulSet."""
    return statefulset(documents)["spec"]["template"]["spec"]["containers"][0]


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        ({"fleet_file": "runs/fleet.json"}, "runs/fleet.json"),
        ({"fleet_file": "deploy/r/../fleet.json"}, "fleet file"),
        ({"files": {"profiles.json": b"{}"}}, "fleet.json"),
        ({"files": {**FILES, "a b": b""}}, "a b"),
        ({"files": {**FILES, "x.json": "text"}}, "x.json"),
        ({"storage_class": "fast"}, "size"),
        ({"storage_class": "Fast", "size": "1Gi"}, "storage class"),
        ({"size": "lots"}, "lots"),
        ({"args": ["--log-level"]}, "tuple"),
        ({"args": ("--log-level",) * 33}, "tuple"),
        ({"args": ("bad\x07",)}, "printable"),
        ({"args": ("--fleet=/x.json",)}, "--fleet"),
        ({"args": ("--lease",)}, "--lease-path"),
        ({"args": ("-h",)}, "-h"),
        ({"args": ("--version",)}, "--version"),
    ],
    ids=[
        "fleet-outside-deploy",
        "fleet-parent",
        "fleet-file-missing",
        "file-key",
        "file-text",
        "class-without-size",
        "class-name",
        "size",
        "args-list",
        "args-count",
        "args-control",
        "reserved-option",
        "abbreviated-reserved-option",
        "short-option",
        "unknown-option",
    ],
)
def test_routers_refuses_settings_that_would_break_the_pair(change, cause):
    with pytest.raises(ValueError, match=cause):
        settings(**change)


def test_routers_accepts_serve_options_and_their_values():
    found = settings(args=("--log-level", "debug", "--max-concurrent=8", "--lease-ttl", "-1.5"))

    assert found.args[-1] == "-1.5"


def test_routers_of_reads_the_fleets_spec_routers():
    found = objects.Routers.of(
        {"storageClassName": "fast", "size": "2Gi", "args": ["--log-level", "info"]},
        FLEET_FILE,
        FILES,
    )

    assert (found.storage_class, found.size, found.args) == ("fast", "2Gi", ("--log-level", "info"))


def test_routers_returns_the_packed_files_the_service_and_a_statefulset_of_two(fleet):
    documents = objects.routers(fleet, settings())

    kinds = [document["kind"] for document in documents]
    assert kinds == ["ConfigMap", "Service", "StatefulSet"]
    assert documents[0]["immutable"] is True
    assert documents[0]["metadata"]["name"] == f"{settings().fleet_map()}-0"
    assert statefulset(documents)["spec"]["replicas"] == 2
    assert documents[1]["spec"]["publishNotReadyAddresses"] is True


def test_router_command_names_the_fleet_file_lease_and_status_and_escapes_fleet_options(fleet):
    documents = objects.routers(fleet, settings(args=("--log-level", "$(HOME)")))

    command = router(documents)["command"]
    assert command[command.index("--fleet") + 1] == "/narwhal-state/deploy/r/fleet/fleet.json"
    assert command[command.index("--kubernetes-lease") + 1] == "narwhal-router"
    assert command[-2:] == ["--log-level", "$$(HOME)"]


def test_router_pods_read_both_credentials_from_files_of_their_secrets(fleet):
    spec = statefulset(objects.routers(fleet, settings()))["spec"]["template"]["spec"]
    container = router(objects.routers(fleet, settings()))

    assert credential_files(spec) == {
        "NARWHAL_ROUTER_TOKEN": {"name": "narwhal-router-token", "key": "token"},
        "NARWHAL_ENGINE_KEY": {"name": "narwhal-engine-key", "key": "key"},
    }
    assert secret_variables(spec) == []
    assert credential_files_module.mount() in container["volumeMounts"]
    names = {item["name"]: item for item in container["env"]}
    assert names["NARWHAL_ROUTERS_DOMAIN"]["value"] == "routers.narwhal.svc.cluster.local"


def test_router_pods_mount_the_attestation_key_from_its_secret(fleet):
    documents = objects.routers(fleet, settings())

    volumes = statefulset(documents)["spec"]["template"]["spec"]["volumes"]
    [volume] = [v for v in volumes if "secret" in v]
    mounts = {m["name"]: m for m in router(documents)["volumeMounts"]}
    assert volume["secret"]["secretName"] == "narwhal-attestation-key"
    assert mounts[volume["name"]] == {
        "name": volume["name"],
        "mountPath": "/narwhal-attestation",
        "readOnly": True,
    }


def test_router_command_loads_the_credential_files_before_the_router_starts(fleet):
    command = router(objects.routers(fleet, settings()))["command"]

    loader = credential_files_module.prefix(["NARWHAL_ROUTER_TOKEN", "NARWHAL_ENGINE_KEY"])
    prefix = [part.replace("$", "$$") for part in loader]
    assert command[: len(prefix)] == prefix
    assert command[len(prefix) : len(prefix) + 3] == ["python3", "-I", "-c"]
    assert "$(NARWHAL_POD_IP)" in command


def test_routers_need_the_control_token(fleet):
    with pytest.raises(ValueError, match="controlTokenSecret"):
        objects.routers(dataclasses.replace(fleet, control_token=None), settings())


def test_router_grace_period_follows_the_graceful_timeout_option(fleet):
    default = statefulset(objects.routers(fleet, settings()))
    longer = statefulset(objects.routers(fleet, settings(args=("--graceful-timeout", "90"))))

    grace = [
        d["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] for d in (default, longer)
    ]
    assert grace[1] - grace[0] == 60
    assert grace[0] > 30


def test_routers_refuse_a_fleet_file_that_is_no_json_object(fleet):
    with pytest.raises(ValueError, match="JSON object"):
        objects.routers(fleet, settings(files={"fleet.json": b"[]"}))


def test_routers_without_a_storage_class_keep_state_in_a_limited_emptydir(fleet):
    found = statefulset(objects.routers(fleet, settings(size="3Gi")))

    volumes = {volume["name"]: volume for volume in found["spec"]["template"]["spec"]["volumes"]}
    assert volumes["router-state"] == {"name": "router-state", "emptyDir": {"sizeLimit": "3Gi"}}
    assert "volumeClaimTemplates" not in found["spec"]


def test_routers_with_a_storage_class_claim_a_volume_each(fleet):
    found = statefulset(objects.routers(fleet, settings(storage_class="fast", size="2Gi")))

    [claim] = found["spec"]["volumeClaimTemplates"]
    assert claim["metadata"]["name"] == "router-state"
    assert claim["spec"]["storageClassName"] == "fast"
    assert claim["spec"]["resources"]["requests"]["storage"] == "2Gi"
    names = [volume["name"] for volume in found["spec"]["template"]["spec"]["volumes"]]
    assert "router-state" not in names


def test_packed_files_are_the_same_for_the_same_files():
    assert settings().packed() == settings().packed()
    assert settings().fleet_map() != settings(files={**FILES, "extra.json": b"1"}).fleet_map()


def test_unpack_restores_each_file_from_its_configmaps(fleet, tmp_path, monkeypatch):
    large = random.Random(0).randbytes(1500 * 1024)
    routers = settings(files={**FILES, "calibration.json": large})
    source, target = tmp_path / "packed", tmp_path / "unpacked"
    source.mkdir()
    target.mkdir()
    maps = objects.router_fleet(fleet, routers)
    for document in maps:
        for key, data in document["binaryData"].items():
            (source / key).write_bytes(base64.b64decode(data))
    command = objects.router_unpack(fleet, routers)["command"]
    monkeypatch.setattr(sys, "argv", ["unpack", command[4], str(source), str(target)])

    exec(command[3], {"__name__": "__main__"})

    assert len(maps) == 2
    assert {path.name: path.read_bytes() for path in target.iterdir()} == routers.files


def test_unpack_refuses_a_file_that_differs_from_its_pin(fleet, tmp_path, monkeypatch):
    routers = settings()
    command = objects.router_unpack(fleet, routers)["command"]
    pins = {**routers.pins(), "profiles.json": hashlib.sha256(b"other").hexdigest()}
    for document in objects.router_fleet(fleet, routers):
        for key, data in document["binaryData"].items():
            (tmp_path / key).write_bytes(base64.b64decode(data))
    monkeypatch.setattr(sys, "argv", ["unpack", json.dumps(pins), str(tmp_path), str(tmp_path)])

    with pytest.raises(SystemExit, match=r"profiles\.json"):
        exec(command[3], {"__name__": "__main__"})


def test_haproxy_config_forwards_to_each_router_pod_by_its_cluster_name():
    config = objects.haproxy_config("narwhal", "cluster.local")

    assert "server router-a router-0.routers.narwhal.svc.cluster.local:8000" in config
    assert "server router-b router-1.routers.narwhal.svc.cluster.local:8000" in config
    assert "ROUTER_A_ADDRESS" not in config
    assert "resolvers kubernetes" in config
    assert [line.strip() for line in config.splitlines() if line.strip().startswith("bind ")] == [
        "bind :8000 proto h1"
    ]


def test_haproxy_runs_its_config_and_leaves_a_lost_node_after_30_seconds(fleet):
    configmap, deployment, service = objects.haproxy(dataclasses.replace(fleet, haproxy_replicas=2))

    template = deployment["spec"]["template"]
    digest = hashlib.sha256(configmap["data"]["haproxy.cfg"].encode()).hexdigest()
    assert template["metadata"]["annotations"]["narwhal-inference.com/config-sha256"] == digest
    assert deployment["spec"]["replicas"] == 2
    assert template["spec"]["containers"][0]["image"] == fleet.haproxy_image
    assert {t["tolerationSeconds"] for t in template["spec"]["tolerations"]} == {30}
    assert template["spec"]["topologySpreadConstraints"][0]["topologyKey"] == (
        "kubernetes.io/hostname"
    )
    assert service["spec"]["ports"][0]["port"] == 8000


def test_router_and_haproxy_containers_request_cpu_and_memory(fleet):
    _, deployment, _ = objects.haproxy(fleet)
    [haproxy] = deployment["spec"]["template"]["spec"]["containers"]

    assert router(objects.routers(fleet, settings()))["resources"] == {
        "requests": {"cpu": "500m", "memory": "512Mi"}
    }
    assert haproxy["resources"] == {"requests": {"cpu": "100m", "memory": "256Mi"}}


def test_a_fleet_overrides_the_requests_of_the_router_and_haproxy_containers(fleet):
    found = objects.Routers.of({"requests": {"cpu": "2"}}, FLEET_FILE, FILES)
    changed = dataclasses.replace(fleet, haproxy_requests={"memory": "1Gi"})
    _, deployment, _ = objects.haproxy(changed)
    [haproxy] = deployment["spec"]["template"]["spec"]["containers"]

    assert router(objects.routers(changed, found))["resources"] == {
        "requests": {"cpu": "2", "memory": "512Mi"}
    }
    assert haproxy["resources"] == {"requests": {"cpu": "100m", "memory": "1Gi"}}


def test_haproxy_needs_its_image(fleet):
    with pytest.raises(ValueError, match="image"):
        objects.haproxy(dataclasses.replace(fleet, haproxy_image=None))


@pytest.mark.parametrize(
    ("nodes", "replicas"),
    [([], 1), (["a", "a"], 1), (["a", "b", "b"], 2), (["a", "b", "c"], 2)],
    ids=["none", "one-node", "two-nodes", "three-nodes"],
)
def test_haproxy_replicas_follow_the_engine_nodes_up_to_two(nodes, replicas):
    assert objects.haproxy_replicas(nodes) == replicas


def test_deployment_status_holds_the_document_as_json(fleet):
    found = objects.deployment_status(fleet, {"schema": "narwhal.deployment-status"})

    assert found["metadata"]["name"] == "deployment-status"
    assert json.loads(found["data"]["deployment-status.json"]) == {
        "schema": "narwhal.deployment-status"
    }


def test_deployment_status_refuses_a_document_over_one_mebibyte(fleet):
    with pytest.raises(ValueError, match="1 MiB"):
        objects.deployment_status(fleet, {"engines": "x" * 1024 * 1024})


@pytest.mark.parametrize(
    ("addresses", "targets"),
    [(["10.0.0.1:8010"], [{"targets": ["10.0.0.1:8010"]}]), ([], [])],
    ids=["sidecars", "none"],
)
def test_sidecar_targets_lists_the_sidecars_for_prometheus(fleet, addresses, targets):
    found = objects.sidecar_targets(fleet, addresses)

    assert json.loads(found["data"]["sidecars.json"]) == targets


def live(owner, kind: str, name: str, **metadata) -> dict:
    """Live object owned by the fleet."""
    found = {"name": name, "namespace": "narwhal", "uid": f"uid-{name}"}
    found["ownerReferences"] = [owner.reference()]
    return {"kind": kind, "metadata": {**found, **metadata}}


def test_prune_deletes_what_the_fleet_controls_and_no_longer_wants_in_deletion_order(owner):
    desired = [live(owner, "Service", "routers")]
    objects_live = [
        live(owner, "ConfigMap", "router-fleet-old-0"),
        live(owner, "ConfigMap", "mounted"),
        live(owner, "Service", "routers"),
        live(owner, "Job", "gate-b"),
        live(owner, "Deployment", "haproxy"),
        live(owner, "Job", "gate-a", deletionTimestamp="2026-01-01T00:00:00Z"),
        live(owner, "Secret", "narwhal-engine-key"),
        live(owner, "StatefulSet", "engine", namespace="other"),
        {"kind": "Job", "metadata": {"name": "foreign", "namespace": "narwhal"}},
    ]
    pods = [
        {"spec": {"volumes": [{"projected": {"sources": [{"configMap": {"name": "mounted"}}]}}]}}
    ]

    found = objects.prune(owner, desired, objects_live, pods)

    assert [(d.kind, d.name) for d in found] == [
        ("Deployment", "haproxy"),
        ("Job", "gate-b"),
        ("ConfigMap", "router-fleet-old-0"),
    ]
    assert found[0].options()["preconditions"] == {"uid": "uid-haproxy"}
    assert found[0].options()["propagationPolicy"] == "Background"


def test_prune_refuses_a_desired_object_of_another_owner(owner):
    other = dataclasses.replace(owner, uid="another")

    with pytest.raises(ValueError, match="Service routers"):
        objects.prune(owner, [live(other, "Service", "routers")], [])


def test_mounted_maps_names_direct_and_projected_configmaps():
    pods = [
        {"spec": {"volumes": [{"configMap": {"name": "a"}}, {"emptyDir": {}}]}},
        {"spec": {"volumes": [{"projected": {"sources": [{"configMap": {"name": "b"}}, {}]}}]}},
        {},
    ]

    assert objects.mounted_maps(pods) == {"a", "b"}


def test_a_deletion_without_a_uid_has_no_options():
    with pytest.raises(ValueError, match="Job gate"):
        objects.Deletion("Job", "gate", "narwhal", None).options()
