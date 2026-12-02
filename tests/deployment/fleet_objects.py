"""Fleets and the Kubernetes objects the target builds from them."""

import base64
import copy
import gzip
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes.objects import ApiKey, Fleet, GateJob, Owner, Routers
from narwhal.deployment.launch_engine import kubernetes as launch_kubernetes
from narwhal.deployment.spec import fleet_env
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.deployment.spec.fleet_resource import patterns
from narwhal.runtime.control_token import ROUTER_TOKEN_ENV
from tests.deployment import chart_fixtures

OWNER = Owner("fleet", "0b6f4c1e-5d1a-4c55-9f7e-3a1f0f5e9a11", chart_fixtures.NAMESPACE)


def fleet(owner: Owner = OWNER, **overrides: Any) -> Fleet:
    engines = INPUTS["engines"]
    key = INPUTS["credentials"]["engineApiKey"]
    settings: dict[str, Any] = {
        "owner": owner,
        "narwhal_image": INPUTS["images"]["narwhal"],
        "haproxy_image": INPUTS["images"]["haproxy"],
        "fabric_image": INPUTS["images"]["host"],
        "state_claim": STATE_CLAIM,
        "api_key": ApiKey(key["env"], key["secretName"], key["key"]),
        "control_token": CONTROL,
        "engine_account": engines["podTemplate"]["serviceAccountName"],
        "rdma_resource": engines["rdmaResource"],
        "model_volume": engines["modelVolume"],
        "cluster_domain": INPUTS["haproxy"]["clusterDomain"],
        "haproxy_replicas": INPUTS["haproxy"]["replicas"],
    }
    settings.update(overrides)
    return Fleet(**settings)


def everything(target: Fleet | None = None) -> list[dict]:
    target = target or fleet()
    documents = objects.engines(target, INPUTS["engines"])
    documents += [objects.job(target, gate(item)) for item in INPUTS["gates"]]
    documents += [
        objects.inputs(target, gate(item), {"inputs.json": b"{}"})
        for item in INPUTS["gates"]
        if item.get("inputs")
    ]
    return documents + objects.haproxy(target) + objects.routers(target, router_settings())


def router_settings(**overrides: Any) -> Routers:
    values = ROUTER_INPUTS["routers"]
    settings: dict[str, Any] = {
        "fleet_file": values["fleet"],
        "files": ROUTER_FILES,
        "storage_class": values["storageClassName"],
        "size": values["size"],
        "args": tuple(values["args"]),
    }
    settings.update(overrides)
    return Routers(**settings)


def router_fleet(**overrides: Any) -> Fleet:
    inputs = ROUTER_INPUTS
    key = inputs["credentials"]["engineApiKey"]
    token = inputs["credentials"]["routerControlToken"]
    settings: dict[str, Any] = {
        "narwhal_image": inputs["images"]["narwhal"],
        "state_claim": inputs["stateClaim"],
        "api_key": ApiKey(key["env"], key["secretName"], key["key"]),
        "control_token": ApiKey(token["env"], token["secretName"], token["key"]),
        "cluster_domain": inputs["haproxy"]["clusterDomain"],
    }
    settings.update(overrides)
    return fleet(**settings)


def unpacked(documents: list[dict]) -> dict[str, bytes]:
    parts: dict[str, dict[int, bytes]] = {}
    for document in documents:
        if document["kind"] != "ConfigMap" or "binaryData" not in document:
            continue
        for key, value in document["binaryData"].items():
            name, _, index = key.rpartition(".gz.")
            parts.setdefault(name, {})[int(index)] = base64.b64decode(value)
    return {
        name: gzip.decompress(b"".join(found[i] for i in range(len(found))))
        for name, found in parts.items()
    }


_INPUTS = json.loads((Path(__file__).parent / "kubernetes_inputs.json").read_text())

INPUTS = _INPUTS["fleet"]

PLACEMENT = _INPUTS["placement"]

ROUTER_INPUTS = _INPUTS["routers"]

GOLDEN = Path(__file__).parent / "golden"

CONTROL = ApiKey(ROUTER_TOKEN_ENV, "router-token", "token")

STATE_CLAIM = "narwhal-state"


def gate(entry: dict, **overrides: Any) -> GateJob:
    settings: dict[str, Any] = {
        "name": entry["name"],
        "kind": entry["kind"],
        "command": entry["command"],
        "deadline_seconds": entry["deadlineSeconds"],
        "keep": entry["keep"],
        "node": entry.get("node"),
        "env": entry.get("env", {}),
        "resources": entry.get("resources", {}),
        "image": entry.get("image"),
        "runtime_class": entry.get("runtimeClassName"),
        "host_network": entry.get("hostNetwork", False),
        "inputs": entry.get("inputs"),
        "model_volume": entry.get("modelVolume"),
        "service_account": entry.get("serviceAccount", False),
    }
    settings.update(overrides)
    return GateJob(**settings)


ROUTER_FILES = {
    "fleet.json": b'{"model": "m", "profiles": {"path": "profiles.json"}}\n',
    "profiles.json": b'{"profiles": []}\n',
}

CONTROLLER_NAME = "fleet-controller"

CONTROLLER_USER = f"system:serviceaccount:{chart_fixtures.NAMESPACE}:{CONTROLLER_NAME}"


def policy_refusals(
    document: dict,
    requester: str = CONTROLLER_USER,
    *,
    volumes: fleet_env.VolumePolicy | None = None,
    runtime_classes: tuple[str, ...] = (),
    state_claim: str = "narwhal-state",
    sidecar: tuple[int, int] = (10002, 10001),
) -> list[str]:
    allowed = volumes or fleet_env.VolumePolicy()
    pod = document["spec"]["template"]
    spec = pod["spec"]
    labels = (pod.get("metadata") or {}).get("labels") or {}
    component = (
        labels.get("app.kubernetes.io/component", "")
        if labels.get("app.kubernetes.io/name") == "narwhal"
        else ""
    )
    trusted = document["kind"] if requester == CONTROLLER_USER else ""
    controlled = component in POLICY_KINDS and trusted in POLICY_KINDS[component]
    engine = component == "engine" and controlled
    host_network_gate = (
        component == "gate"
        and controlled
        and labels.get(fleet_resource.GATE_LABEL) in objects.HOST_NETWORK_KINDS
    )
    host_network_allowed = engine or host_network_gate
    rocm_engine = engine and any(
        key.startswith(launch_kubernetes.ROCM_RESOURCE_PREFIX)
        for c in spec["containers"]
        for key in ((c.get("resources") or {}).get("limits") or {})
    )
    model_writer = (
        component == "gate"
        and controlled
        and labels.get(fleet_resource.GATE_LABEL) in objects.MODEL_WRITE_KINDS
    )
    containers = [
        *spec["containers"],
        *spec.get("initContainers", []),
        *spec.get("ephemeralContainers", []),
    ]
    checkpoint = engine and any(c["name"] == "checkpoint" for c in spec.get("initContainers", []))
    pod_context = spec.get("securityContext") or {}
    contexts = [pod_context] if "securityContext" in spec else []
    contexts += [c["securityContext"] for c in containers if "securityContext" in c]
    pod_seccomp = (pod_context.get("seccompProfile") or {}).get("type", "")
    volumes = spec.get("volumes", [])
    model = objects.MODEL_VOLUME

    def context(c: dict) -> dict:
        return c.get("securityContext") or {}

    def seccomp(c: dict) -> str:
        found = context(c).get("seccompProfile")
        return found["type"] if found else pod_seccomp

    def adds(c: dict) -> list[str]:
        return (context(c).get("capabilities") or {}).get("add") or []

    annotations = (pod.get("metadata") or {}).get("annotations") or {}
    controller_path = (
        document["kind"] == "Deployment"
        and document["metadata"]["name"] == CONTROLLER_NAME
        and requester == INSTALLER
    )
    state_volumes = {
        v["name"]
        for v in volumes
        if (v.get("persistentVolumeClaim") or {}).get("claimName") == state_claim
    }

    def state_mount(m: dict) -> bool:
        path = m.get("subPath", "")
        return bool(
            STATE_SUBPATH.fullmatch(path) or (m.get("readOnly") and RUN_SUBPATH.fullmatch(path))
        )

    account = spec.get("serviceAccountName", spec.get("serviceAccount", ""))
    rules = {
        "host network": not spec.get("hostNetwork") or host_network_allowed,
        "reserved label": component not in POLICY_KINDS or controlled,
        "relabel": True,
        "host namespaces": not spec.get("hostPID") and not spec.get("hostIPC"),
        "privileged": not any(context(c).get("privileged") for c in containers),
        "capabilities": all(
            (a == "IPC_LOCK" and host_network_allowed)
            or (a in ("CHOWN", "FOWNER") and c["name"] == "checkpoint" and checkpoint)
            for c in containers
            for a in adds(c)
        ),
        "seccomp": rocm_engine
        or all(seccomp(c) in ("RuntimeDefault", "Localhost") for c in containers),
        "host ports": all(
            not port.get("hostPort")
            or (spec.get("hostNetwork") and port["hostPort"] == port["containerPort"])
            for c in containers
            for port in c.get("ports", [])
        ),
        "SELinux": all(
            "seLinuxOptions" not in s
            or (
                s["seLinuxOptions"].get("type", "") in SELINUX_TYPES
                and "user" not in s["seLinuxOptions"]
                and "role" not in s["seLinuxOptions"]
            )
            for s in contexts
        ),
        "AppArmor": all(
            (s.get("appArmorProfile") or {}).get("type") != "Unconfined" for s in contexts
        )
        and not any(
            key.partition("/")[0] == "container.apparmor.security.beta.kubernetes.io"
            and value == "unconfined"
            for key, value in annotations.items()
        ),
        "procMount": all(context(c).get("procMount", "Default") == "Default" for c in containers),
        "Windows host process": not any(
            (s.get("windowsOptions") or {}).get("hostProcess") for s in contexts
        ),
        "sysctls": all(item["name"] in SYSCTLS for item in pod_context.get("sysctls", [])),
        "RuntimeClass": "runtimeClassName" not in spec
        or spec["runtimeClassName"] in runtime_classes,
        "image digest": all(
            "image" in c and re.search(patterns.DIGEST, c["image"]) for c in containers
        ),
        "volume types": all(
            v["name"] == model or any(kind in v for kind in VOLUME_TYPES) for v in volumes
        ),
        "model volume source": all(
            v["name"] != model or any(kind in v for kind in allowed.sources) for v in volumes
        ),
        "model hostPath": all(
            v["name"] != model
            or "hostPath" not in v
            or (v["hostPath"].get("type") == "Directory" and model_volume_allowed(v, allowed))
            for v in volumes
        ),
        "model nfs": all(
            v["name"] != model or "nfs" not in v or model_volume_allowed(v, allowed)
            for v in volumes
        ),
        "model csi": all(
            v["name"] != model or "csi" not in v or model_volume_allowed(v, allowed)
            for v in volumes
        ),
        "model read-only": model_writer
        or all(
            m["name"] != model or m.get("readOnly")
            for c in containers
            for m in c.get("volumeMounts", [])
        ),
        "controller ServiceAccount": account != CONTROLLER_NAME or controller_path,
        "router ServiceAccount": account != objects.ROUTER_ACCOUNT
        or (document["kind"] == "StatefulSet" and requester == CONTROLLER_USER),
        "state claim": not any(
            (v.get("persistentVolumeClaim") or {}).get("claimName") == state_claim for v in volumes
        )
        or (component == "gate" and controlled)
        or controller_path,
        "state subPath": controller_path
        or all(
            m["name"] not in state_volumes or state_mount(m)
            for c in containers
            for m in c.get("volumeMounts", [])
        ),
        "checked launch": True,
        "attestation port": True,
        "ephemeral containers": True,
        "pod images": True,
        "Job pods": True,
        "engine identities": not engine
        or (
            not {"supplementalGroups", "fsGroup"} & set(pod_context)
            and all(
                (context(c).get("runAsUser"), context(c).get("runAsGroup"))
                == (sidecar if c["name"] == "attestation" else (0, 0))
                for c in containers
            )
        ),
    }
    return [name for name, holds in rules.items() if not holds]


INSTALLER = "user:installer"

STATE_SUBPATH = re.compile(r"deploy/.*")

RUN_SUBPATH = re.compile(r"runs/[^/]+/[^/]+/(run[.]json|stages/.+)")

POLICY_KINDS = {
    "engine": ["StatefulSet"],
    "router": ["StatefulSet"],
    "gate": ["Job"],
    "haproxy": ["Deployment", "ReplicaSet"],
}

SYSCTLS = {
    "kernel.shm_rmid_forced",
    "net.ipv4.ip_local_port_range",
    "net.ipv4.ip_unprivileged_port_start",
    "net.ipv4.tcp_syncookies",
    "net.ipv4.ping_group_range",
    "net.ipv4.ip_local_reserved_ports",
    "net.ipv4.tcp_keepalive_time",
    "net.ipv4.tcp_fin_timeout",
    "net.ipv4.tcp_keepalive_intvl",
    "net.ipv4.tcp_keepalive_probes",
}

SELINUX_TYPES = {"", "container_t", "container_init_t", "container_kvm_t", "container_engine_t"}

VOLUME_TYPES = (
    "configMap",
    "secret",
    "emptyDir",
    "projected",
    "downwardAPI",
    "persistentVolumeClaim",
)


def model_volume_allowed(volume: dict, policy: fleet_env.VolumePolicy) -> bool:
    [(kind, settings)] = [(k, v) for k, v in volume.items() if k != "name"]
    source = fleet_env.VolumePolicy(
        (*policy.sources, kind),
        policy.host_path_prefixes,
        policy.nfs_servers,
        policy.csi_drivers,
        policy.nfs_path_prefixes,
    )
    try:
        fleet_env.check_model_volume(
            {"spec": {"engines": {"modelVolume": {kind: settings}}}}, source
        )
    except ValueError:
        return False
    return True


def entry(name: str) -> dict:
    [found] = [item for item in INPUTS["gates"] if item["name"] == name]
    return copy.deepcopy(found)


ROOT = Path(__file__).resolve().parents[2]


GROUP = objects.GROUP


OTHER = Owner("fleet", "6a3c2b9d-1e8f-4f70-8b2a-5c4d3e2f1a00", chart_fixtures.NAMESPACE)


def metadata_blocks(document: Any) -> list[dict]:
    found = []
    if isinstance(document, dict):
        for key, value in document.items():
            if key == "metadata" and isinstance(value, dict):
                found.append(value)
            else:
                found += metadata_blocks(value)
    elif isinstance(document, list):
        for value in document:
            found += metadata_blocks(value)
    return found


def by_name(documents: list[dict]) -> dict[tuple[str, str], dict]:
    return {(d["kind"], d["metadata"]["name"]): d for d in documents}


def template(document: dict) -> dict:
    return document["spec"]["template"]["spec"]


def live(document: dict, *, uid: str = "", owner: Owner | None = OWNER, **meta: Any) -> dict:
    document = copy.deepcopy(document)
    document["metadata"]["uid"] = (
        uid
        or hashlib.sha256(
            json.dumps(document["metadata"]["name"] + document["kind"]).encode()
        ).hexdigest()[:8]
    )
    if owner is None:
        document["metadata"].pop("ownerReferences", None)
    else:
        document["metadata"]["ownerReferences"] = [owner.reference()]
    document["metadata"].update(meta)
    return document


def named(
    kind: str,
    name: str,
    owner: Owner | None = OWNER,
    namespace: str = chart_fixtures.NAMESPACE,
    **meta: Any,
) -> dict:
    api = {"Deployment": "apps/v1", "StatefulSet": "apps/v1", "Job": "batch/v1"}
    return live(
        {
            "apiVersion": api.get(kind, "v1"),
            "kind": kind,
            "metadata": {"name": name, "namespace": namespace},
        },
        owner=owner,
        **meta,
    )


def recorded(documents: list[dict]) -> list[dict]:
    """Return `documents` as a golden records them: packed files unpacked, the version label masked.

    The gzip bytes differ between zlib builds, and the version label changes with each release.
    """
    found = copy.deepcopy(documents)

    def mask(value: Any) -> None:
        if isinstance(value, dict):
            if objects.VERSION_LABEL in value:
                value[objects.VERSION_LABEL] = "<version>"
            for item in value.values():
                mask(item)
        elif isinstance(value, list):
            for item in value:
                mask(item)

    mask(found)
    for document in found:
        if document["kind"] == "ConfigMap" and "binaryData" in document:
            files = unpacked([document])
            document["binaryData"] = {name: data.decode() for name, data in files.items()}
    return found
