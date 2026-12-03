"""Tests for the owner, metadata, generated Secrets and fleet settings of the objects."""

from __future__ import annotations

import base64
import dataclasses

import pytest

from narwhal.deployment.kubernetes import objects

from .conftest import NARWHAL_IMAGE, UID


def stored_fleet(**metadata: str) -> dict:
    """Stored NarwhalFleet with extra metadata."""
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet", "uid": UID, "namespace": "narwhal", **metadata},
    }


def test_owner_of_a_stored_fleet_is_its_controlling_reference():
    owner = objects.Owner.of(stored_fleet())

    assert owner == objects.Owner("fleet", UID, "narwhal")
    assert owner.reference() == {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "name": "fleet",
        "uid": UID,
        "controller": True,
    }


@pytest.mark.parametrize(
    ("document", "cause"),
    [
        ({**stored_fleet(), "kind": "Deployment"}, "NarwhalFleet"),
        (stored_fleet(uid=""), "no uid"),
        (stored_fleet(namespace="Not_A_Label"), "namespace"),
        (stored_fleet(name="UPPER"), "name"),
    ],
    ids=["other-kind", "unsaved", "bad-namespace", "bad-name"],
)
def test_owner_of_refuses_a_fleet_objects_cannot_name(document, cause):
    with pytest.raises(ValueError, match=cause):
        objects.Owner.of(document)


def test_metadata_labels_the_component_and_names_the_fleet_as_owner(owner):
    found = objects.metadata(owner, "engines", "engine", extra={"gate": "discovery"})

    assert found["namespace"] == "narwhal"
    assert found["ownerReferences"] == [owner.reference()]
    assert found["labels"]["app.kubernetes.io/name"] == "narwhal"
    assert found["labels"]["app.kubernetes.io/component"] == "engine"
    assert found["labels"]["app.kubernetes.io/managed-by"] == "narwhal-controller"
    assert found["labels"]["narwhal-inference.com/gate"] == "discovery"
    assert "+" not in found["labels"]["app.kubernetes.io/version"]


@pytest.mark.parametrize(
    ("block", "cause"),
    [
        ({"labels": {"app.kubernetes.io/instance": "narwhal"}}, "app.kubernetes.io/instance"),
        ({"labels": {"app.kubernetes.io/managed-by": "Helm"}}, "managed-by"),
        ({"annotations": {"argocd.argoproj.io/sync-wave": "1"}}, "argocd.argoproj.io/sync-wave"),
        ({"annotations": {"meta.helm.sh/release-name": "n"}}, "meta.helm.sh/release-name"),
        ({"labels": {"team": "inference"}}, "team"),
        ({"annotations": {"app.kubernetes.io/name": "narwhal"}}, "app.kubernetes.io/name"),
        ({"labels": {"narwhal-inference.com/run": "not a value"}}, "narwhal-inference.com/run"),
    ],
    ids=[
        "helm-instance",
        "helm-managed-by",
        "argo",
        "helm-meta",
        "unlisted",
        "label-key-as-annotation",
        "invalid-label-value",
    ],
)
def test_check_metadata_refuses_a_key_outside_the_allow_list_at_any_depth(block, cause):
    document = {
        "kind": "Deployment",
        "metadata": {"name": "haproxy"},
        "spec": {"template": {"metadata": block}},
    }

    with pytest.raises(ValueError, match=cause):
        objects.check_metadata(document)


def test_check_metadata_accepts_the_controllers_own_keys(owner):
    managed = objects.metadata(
        owner, "router", "router", annotations={"narwhal-inference.com/x": "y"}
    )

    objects.check_metadata({"kind": "Service", "metadata": managed})


@pytest.mark.parametrize(
    ("change", "controls"),
    [
        ({}, True),
        ({"controller": False}, False),
        ({"uid": "another"}, False),
        ({"kind": "Deployment"}, False),
        ({"apiVersion": "example.com/v1"}, False),
    ],
    ids=["controller", "owner-only", "other-uid", "other-kind", "other-group"],
)
def test_controlled_needs_a_controller_reference_to_this_fleet(owner, change, controls):
    document = {"metadata": {"ownerReferences": [{**owner.reference(), **change}]}}

    assert objects.controlled(owner, document) is controls


def test_generated_secret_is_an_immutable_opaque_secret_the_fleet_owns(owner):
    secret = objects.generated_secret(owner, "narwhal-router-token", "token", "ab12")

    assert (secret["kind"], secret["type"], secret["immutable"]) == ("Secret", "Opaque", True)
    assert base64.b64decode(secret["data"]["token"]) == b"ab12"
    assert objects.controlled(owner, secret)


@pytest.mark.parametrize(
    ("name", "key", "cause"),
    [("Bad_Name", "token", "Secret's name"), ("narwhal-router-token", "a/b", "a/b")],
    ids=["name", "key"],
)
def test_generated_secret_refuses_a_name_or_key_kubernetes_refuses(owner, name, key, cause):
    with pytest.raises(ValueError, match=cause):
        objects.generated_secret(owner, name, key, "v")


def test_api_key_is_set_from_its_secret_key():
    key = objects.ApiKey("NARWHAL_ENGINE_KEY", "engine-key-v2", "key")

    assert key.variable() == {
        "name": "NARWHAL_ENGINE_KEY",
        "valueFrom": {"secretKeyRef": {"name": "engine-key-v2", "key": "key"}},
    }


@pytest.mark.parametrize(
    ("env", "secret", "key", "cause"),
    [
        ("1KEY", "s", "k", "1KEY"),
        ("KEY", "S!", "k", "KEY Secret"),
        ("KEY", "s", "k/k", "k/k"),
    ],
    ids=["variable", "secret", "key"],
)
def test_api_key_refuses_a_malformed_reference(env, secret, key, cause):
    with pytest.raises(ValueError, match=cause):
        objects.ApiKey(env, secret, key)


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        ({"narwhal_image": "registry/narwhal:latest"}, "Narwhal image"),
        ({"haproxy_image": "haproxy:3.4"}, "HAProxy image"),
        ({"fabric_image": "host:1"}, "fabric image"),
        ({"state_claim": "State"}, "state claim"),
        ({"cluster_domain": "-bad"}, "cluster domain"),
        ({"engine_account": "narwhal-router"}, "narwhal-router"),
        ({"engine_account": "Bad"}, "ServiceAccount"),
        ({"rdma_resource": "rdma//hca"}, "rdma//hca"),
        ({"model_volume": {"emptyDir": {}}}, "model volume"),
        ({"model_volume": {"persistentVolumeClaim": "models"}}, "model volume"),
        ({"haproxy_replicas": 0}, "replica"),
        ({"run_as_user": 0}, "user ID"),
        ({"run_as_group": 2**31}, "group ID"),
        ({"run_as_user": True}, "user ID"),
        ({"tolerations": ("NoSchedule",)}, "toleration"),
    ],
    ids=[
        "tag-image",
        "haproxy-tag",
        "fabric-tag",
        "claim",
        "domain",
        "router-account",
        "account-name",
        "rdma",
        "volume-kind",
        "volume-shape",
        "replicas",
        "root",
        "group-range",
        "bool-user",
        "toleration",
    ],
)
def test_fleet_refuses_settings_no_object_can_carry(fleet, change, cause):
    with pytest.raises(ValueError, match=cause):
        dataclasses.replace(fleet, **change)


def test_fleet_accepts_the_least_a_fleet_needs(owner):
    found = objects.Fleet(owner, NARWHAL_IMAGE, "narwhal-state")

    assert (found.api_key, found.rdma_resource, found.haproxy_replicas) == (None, None, 1)
