"""Render a Kubernetes launch plan into its engine pod, and check the pod's records."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

from narwhal.files import digest, write_once, write_private

from ...contracts import API_GROUP
from ...engines.pod_identity import SERVICE_ACCOUNT
from ...runtime.control_token import ROUTER_TOKEN_ENV
from ..pipeline import stages
from . import checkpoint as checkpoint_module
from . import pod
from . import verdict as verdict_module
from .backend import plan_launcher
from .check import check_context, finish_check, judge, require_checked
from .checkpoint import json_digest
from .plan import (
    API_KEY_ENV,
    HOOK_MOUNT,
    KV_EVENTS_MOUNT,
    MODEL_MOUNT,
    POD_ADDRESS,
    POD_ADDRESS_ENV,
    read_env,
)

GPU_RESOURCE_ENV = "NARWHAL_KUBERNETES_GPU_RESOURCE"
RDMA_RESOURCE_ENV = "NARWHAL_KUBERNETES_RDMA_RESOURCE"
MODEL_VOLUME_ENV = "NARWHAL_KUBERNETES_MODEL_VOLUME"
API_KEY_SECRET_ENV = "NARWHAL_KUBERNETES_API_KEY_SECRET"
SERVICE_ACCOUNT_ENV = "NARWHAL_KUBERNETES_SERVICE_ACCOUNT"
SIDECAR_IMAGE_ENV = "NARWHAL_KUBERNETES_SIDECAR_IMAGE"
RUNTIME_CLASS_ENV = "NARWHAL_KUBERNETES_RUNTIME_CLASS"
# The attestation sidecar's user, which the chart's settings also name.
SIDECAR_USER_ENV = "NARWHAL_KUBERNETES_SIDECAR_USER"
DEFAULT_SIDECAR_USER = 10002
# Match the chart's controller.runAsUser and runAsGroup; the sidecar's primary group is that group.
RUN_AS_USER_ENV = "NARWHAL_KUBERNETES_RUN_AS_USER"
RUN_AS_GROUP_ENV = "NARWHAL_KUBERNETES_RUN_AS_GROUP"
DEFAULT_RUN_AS = 10001
# The engine, runtime-check and checkpoint containers: root, as the engine images run.
ENGINE_USER = 0
MODEL_VOLUME_SOURCES = ("persistentVolumeClaim", "hostPath", "nfs", "csi")
POD_FILES = {
    "pod.py": Path(pod.__file__),
    "checkpoint.py": Path(checkpoint_module.__file__),
    "verdict.py": Path(verdict_module.__file__),
}
PROBE_READER = "probe_reader.py"
RUNTIME_CHECK_STAGE = "pod-runtime-check"
MANIFESTS = "kubernetes.json"
POD_RECORDS = "pods"
# The kubelet evicts a pod whose volume outgrows the limit.
ENGINE_VOLUME_LIMIT = "64Mi"
EVIDENCE_VOLUME = "narwhal-evidence"
LAUNCH_VOLUME = "narwhal-launch"
LAUNCH_MOUNT = Path("/narwhal-launch")
LAUNCH_FILES = ("launch.json", "container.env")
# The fleet controller sets it after engine-check passes; the admission policy refuses anyone else.
CHECKED_ANNOTATION = f"{API_GROUP}/checked-launch"
DOWNWARD_ENV = (
    (POD_ADDRESS_ENV, "status.podIP"),
    (pod.POD_UID_ENV, "metadata.uid"),
    (pod.NODE_NAME_ENV, "spec.nodeName"),
)
SIDECAR_ENV = (*DOWNWARD_ENV, ("NARWHAL_POD_NAME", "metadata.name"))
SIDECAR = "attestation"
TOKEN_SECONDS = 3600
RBAC_API = "rbac.authorization.k8s.io/v1"
# Isolated mode keeps the hook directory off the import path; -B stops bytecode beside it.
BOOTSTRAP = f"""import hashlib, json, os, runpy, sys
pins = json.loads(sys.argv[1])
for root, files in sorted(pins.items()):
    present = sorted(name for name in os.listdir(root) if not name.startswith('..'))
    if present != sorted(files):
        sys.exit(f'narwhal: {{root}} holds {{present}}, not {{sorted(files)}}')
    for name, pinned in sorted(files.items()):
        path = os.path.join(root, name)
        with open(path, 'rb') as stream:
            if hashlib.sha256(stream.read()).hexdigest() != pinned:
                sys.exit(f'narwhal: {{path}} differs from its pinned SHA-256')
sys.argv = [{str(pod.TOOLS / "pod.py")!r}, *sys.argv[2:]]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
DNS_LABEL = r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?"
DNS_SUBDOMAIN = rf"(?=.{{1,253}}$){DNS_LABEL}(?:\.{DNS_LABEL})*"
RESOURCE_NAME = r"[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?"
UID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def resource_name(env: dict[str, str], variable: str) -> str:
    """Return an extended resource name, `<domain>/<name>` outside the kubernetes.io domain."""
    value = env.get(variable, "")
    domain, _, name = value.partition("/")
    if (
        not re.fullmatch(DNS_SUBDOMAIN, domain)
        or not re.fullmatch(RESOURCE_NAME, name)
        or domain in ("kubernetes.io", "k8s.io")
        or domain.endswith((".kubernetes.io", ".k8s.io"))
    ):
        raise ValueError(
            f"set {variable} to the device plugin's extended resource name, <domain>/<name>"
        )
    return value


def model_volume(env: dict[str, str]) -> dict:
    try:
        source = json.loads(env.get(MODEL_VOLUME_ENV, ""))
    except ValueError:
        source = None
    if (
        not isinstance(source, dict)
        or len(source) != 1
        or next(iter(source)) not in MODEL_VOLUME_SOURCES
        or not isinstance(next(iter(source.values())), dict)
    ):
        raise ValueError(
            f"set {MODEL_VOLUME_ENV} to a JSON volume source with one of "
            f"{', '.join(MODEL_VOLUME_SOURCES)}"
        )
    return source


def api_key_secret(env: Mapping[str, str]) -> dict | None:
    """Return the Secret and key that hold the engine API key, or None for an engine without one.

    The function refuses a launch whose inputs hold the key itself.
    """
    reference = env.get(API_KEY_SECRET_ENV, "")
    if env.get("NARWHAL_ENGINE_API_KEY"):
        raise ValueError(
            "a Kubernetes engine reads its API key from the Secret "
            f"{API_KEY_SECRET_ENV} names; unset NARWHAL_ENGINE_API_KEY so no launch file holds it"
        )
    if not reference:
        return None
    name, _, key = reference.partition("/")
    if not re.fullmatch(DNS_SUBDOMAIN, name) or not re.fullmatch(r"[-._A-Za-z0-9]{1,253}", key):
        raise ValueError(f"set {API_KEY_SECRET_ENV} to <secret name>/<key>")
    return {"name": name, "key": key}


def pod_files(plan: dict) -> dict[str, Path]:
    """Return the source of each file in the pod-step ConfigMap, by file name."""
    engine = plan_launcher(plan)
    modules = {PROBE_READER: engine.probe_reader}
    if engine.pod_inspections is not None:
        modules[f"{pod.INSPECTIONS_MODULE}.py"] = engine.pod_inspections
    files = dict(POD_FILES)
    for name, module in modules.items():
        if module.__file__ is None:
            raise ValueError(f"the engine backend's {name} has no source file")
        files[name] = Path(module.__file__)
    return files


def _non_root(env: Mapping[str, str], variable: str, default: int, what: str) -> int:
    value = env.get(variable, "") or str(default)
    if not re.fullmatch(r"[1-9][0-9]{0,9}", value) or int(value) > 2**31 - 1:
        raise ValueError(f"set {variable} to a non-root {what} ID")
    return int(value)


def run_as(env: Mapping[str, str]) -> tuple[int, int]:
    """Return the non-root user and group the controller and its gate Jobs run as."""
    return (
        _non_root(env, RUN_AS_USER_ENV, DEFAULT_RUN_AS, "user"),
        _non_root(env, RUN_AS_GROUP_ENV, DEFAULT_RUN_AS, "group"),
    )


def sidecar_user(env: Mapping[str, str]) -> int:
    """Return the non-root user the attestation sidecar runs as, `DEFAULT_SIDECAR_USER` unless set.

    The user must differ from `NARWHAL_KUBERNETES_RUN_AS_USER` and `DEFAULT_RUN_AS`.
    """
    user = _non_root(env, SIDECAR_USER_ENV, DEFAULT_SIDECAR_USER, "user")
    taken = {run_as(env)[0]: RUN_AS_USER_ENV, DEFAULT_RUN_AS: "the Narwhal image's own user"}
    if user in taken:
        raise ValueError(
            f"set {SIDECAR_USER_ENV} to a user other than {user}, {taken[user]}: the "
            "controller, the routers and the gate Jobs run as a Narwhal user, which would "
            "read the attestation sidecar's private files"
        )
    return user


def sidecar_image(env: dict[str, str]) -> str:
    image = env.get(SIDECAR_IMAGE_ENV, "")
    if not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image):
        raise ValueError(
            f"set {SIDECAR_IMAGE_ENV} to the Narwhal image's registry digest, "
            "<repository>@sha256:<hex>"
        )
    return image


def hca_device(record: dict) -> tuple[str, int]:
    """Return the HCA and port of the launch record's one `<HCA>:<port>` transfer device."""
    net = record["transfer"]["net_devices"]
    match = re.fullmatch(r"([^,:]+):([1-9][0-9]{0,2})", net)
    if match is None:
        raise ValueError(
            f"{record['role']}: a Kubernetes engine's transfer.net_devices names one HCA and its "
            "port, <HCA>:<port>"
        )
    return match[1], int(match[2])


# AMD GPU device plugin resources; a pod that requests one runs ROCm, without a seccomp filter.
ROCM_RESOURCE_PREFIX = "amd.com/"


def rocm_launch(record: dict, gpu: str) -> bool:
    """Whether the engine pod runs ROCm, from the fleet's GPU resource `gpu`.

    The function refuses a ROCm record on another resource and a CUDA record on an AMD resource.
    """
    rocm = record["gpu_visibility_env"] == "ROCR_VISIBLE_DEVICES"
    amd = gpu.startswith(ROCM_RESOURCE_PREFIX)
    if rocm and not amd:
        raise ValueError(
            f"the engine image reports a ROCm GPU, but the fleet requests {gpu}; a ROCm engine "
            f"requests an {ROCM_RESOURCE_PREFIX} resource, such as {ROCM_RESOURCE_PREFIX}gpu"
        )
    if amd and not rocm:
        raise ValueError(
            f"the fleet requests {gpu}, an AMD GPU, but the engine image reports a CUDA GPU"
        )
    return rocm


def pod_settings(env: dict[str, str], record: dict, plan: dict) -> dict:
    """Return the plan's pod section from the deployment inputs, the launch record and the plan."""
    # A ucx_tcp engine sends KV over the node's network, and so holds no HCA.
    tcp = record["transfer"]["transport"] == "ucx_tcp"
    gpu = resource_name(env, GPU_RESOURCE_ENV)
    rdma = None if tcp else resource_name(env, RDMA_RESOURCE_ENV)
    if gpu == rdma:
        raise ValueError(f"{GPU_RESOURCE_ENV} and {RDMA_RESOURCE_ENV} must name two resources")
    account = env.get(SERVICE_ACCOUNT_ENV, "")
    if not re.fullmatch(DNS_SUBDOMAIN, account):
        raise ValueError(
            f"set {SERVICE_ACCOUNT_ENV} to the service account the attestation sidecar reads "
            "its pod with"
        )
    # A node whose default runtime exposes no accelerators needs the RuntimeClass of one that does.
    runtime_class = env.get(RUNTIME_CLASS_ENV, "")
    if runtime_class and not re.fullmatch(DNS_SUBDOMAIN, runtime_class):
        raise ValueError(f"set {RUNTIME_CLASS_ENV} to a RuntimeClass name, or leave it unset")
    secret = api_key_secret(env)
    hca, port = (None, None) if tcp else hca_device(record)
    budget = stages.seconds(
        "NARWHAL_STAGE_" + RUNTIME_CHECK_STAGE.upper().replace("-", "_") + "_TIMEOUT_SECONDS",
        stages.seconds("NARWHAL_STAGE_TIMEOUT_SECONDS", 300),
    )
    return {
        "gpu_resource": gpu,
        "gpus": len(record["gpu_ids"]),
        "rdma_resource": rdma,
        "hca": hca,
        "hca_port": port,
        **({"net_devices": record["transfer"]["net_devices"]} if tcp else {}),
        "model_volume": model_volume(env),
        "service_account": account,
        "sidecar_image": sidecar_image(env),
        "sidecar_user": sidecar_user(env),
        "sidecar_group": run_as(env)[1],
        **({"api_key_secret": secret} if secret is not None else {}),
        **({"runtime_class": runtime_class} if runtime_class else {}),
        # Docker's ROCm launch runs the engine without a seccomp filter, as this pod does.
        "seccomp_unconfined": rocm_launch(record, gpu),
        "runtime_check_seconds": budget,
        "pod_files_sha256": {name: digest(path) for name, path in pod_files(plan).items()},
    }


def runtime_probe(run: Path, plan: dict, environment: dict[str, str]) -> list[str]:
    """Return the probe arguments the runtime-check init container runs."""
    context = check_context(run, plan, MANIFESTS, environment)
    return plan_launcher(plan).runtime_probe(context)


def delivered_files(plan: dict, plan_sha256: str) -> dict[str, dict[str, str]]:
    """Return the SHA-256 of each file the pod receives, by mount path, from the plan."""
    hooks = {"launch.json": plan_sha256, "launch_engine.py": plan["launcher_sha256"]}
    if "cache_capture_sha256" in plan:
        hooks["sitecustomize.py"] = plan["cache_capture_sha256"]
    for name, content in plan.get("config_files", {}).items():
        hooks[name] = hashlib.sha256(content.encode()).hexdigest()
    return {
        HOOK_MOUNT: dict(sorted(hooks.items())),
        str(pod.TOOLS): dict(sorted(plan["kubernetes"]["pod_files_sha256"].items())),
    }


def literal(value: str) -> str:
    """Escape a value against Kubernetes variable expansion, except the pod address reference."""
    return POD_ADDRESS.join(part.replace("$", "$$") for part in value.split(POD_ADDRESS))


def config_map(name: str, data: dict[str, str]) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name},
        "immutable": True,
        "data": data,
    }


def pod_env(run: Path, plan: dict) -> list[dict]:
    """Return the engine environment, with the downward API values its references use first.

    The engine's credential variable comes from the plan's Secret; container.env never holds it.
    """
    secret = plan["kubernetes"].get("api_key_secret")
    credential = plan_launcher(plan).api_key_env
    env: list[dict] = [
        {"name": name, "valueFrom": {"fieldRef": {"fieldPath": field}}}
        for name, field in DOWNWARD_ENV
    ]
    values: list[dict] = []
    for name, value in read_env(run / "container.env").items():
        if name == credential:
            raise ValueError(
                f"container.env holds the engine credential {name}; a Kubernetes engine reads "
                f"it from the Secret {API_KEY_SECRET_ENV} names"
            )
        values.append({"name": name, "value": literal(value)})
    if secret is not None:
        values.append({"name": credential, "valueFrom": {"secretKeyRef": dict(secret)}})
    return env + sorted(values, key=lambda item: item["name"])


def credential_variables(plan: dict) -> str:
    """Return the variables the serve step redacts from the engine's output, comma-separated."""
    return ",".join(sorted({plan_launcher(plan).api_key_env, ROUTER_TOKEN_ENV}))


def pod_spec(run: Path, plan: dict, probe: list[str], maps: tuple[str, str, str]) -> dict:
    settings = plan["kubernetes"]
    pins = json.dumps(delivered_files(plan, digest(run / "launch.json")), sort_keys=True)

    def command(step: str, *arguments: str) -> list[str]:
        return [literal(part) for part in ("python3", "-I", "-B", "-c", BOOTSTRAP, pins, step)] + [
            literal(argument) for argument in arguments
        ]

    def state(read_only: bool) -> dict:
        return {
            "name": EVIDENCE_VOLUME,
            "mountPath": str(pod.STATE),
            **({"readOnly": True} if read_only else {}),
        }

    hooks = {"name": "narwhal-hooks", "mountPath": HOOK_MOUNT, "readOnly": True}
    model = {"name": "model", "mountPath": MODEL_MOUNT, "readOnly": True}
    delivered = [
        hooks,
        {"name": "narwhal-pod", "mountPath": str(pod.TOOLS), "readOnly": True},
        model,
    ]
    events = (
        [{"name": "kv-events", "mountPath": KV_EVENTS_MOUNT}]
        if plan["kv_events"] is not None
        else []
    )
    engine_volume = {"name": "narwhal-engine", "mountPath": str(pod.ENGINE)}
    serving = [
        *delivered,
        {"name": "cache", "mountPath": "/root/.cache"},
        {"name": "shm", "mountPath": "/dev/shm"},
        *events,
    ]
    env = pod_env(run, plan)
    limits = {settings["gpu_resource"]: str(settings["gpus"])}
    if settings["rdma_resource"] is not None:
        limits[settings["rdma_resource"]] = "1"
    resources = {"limits": limits}
    profile = "Unconfined" if settings["seccomp_unconfined"] else "RuntimeDefault"
    security = {
        "securityContext": {
            # Root, never a Narwhal user or group: those would reach what the sidecar shares.
            "runAsUser": ENGINE_USER,
            "runAsGroup": ENGINE_USER,
            "allowPrivilegeEscalation": False,
            # Docker lifts the locked-memory limit, which RDMA memory registration needs.
            "capabilities": {"drop": ["ALL"], "add": ["IPC_LOCK"]},
            "seccompProfile": {"type": profile},
        }
    }
    hooks_map, steps_map, launch_map = maps
    return {
        "hostNetwork": True,
        "dnsPolicy": "ClusterFirstWithHostNet",
        # Service links would add variables, such as one per Service port, to the engine's own.
        "enableServiceLinks": False,
        # The attestation sidecar binds the engine process to its container through /proc.
        "shareProcessNamespace": True,
        "serviceAccountName": settings["service_account"],
        # Only the sidecar mounts the service account's token.
        "automountServiceAccountToken": False,
        **({"runtimeClassName": settings["runtime_class"]} if "runtime_class" in settings else {}),
        "initContainers": [
            {
                "name": "checkpoint",
                "image": plan["image"],
                # Root with CHOWN and FOWNER alone, to hand the pod directory to the sidecar's user.
                "command": command("checkpoint", str(settings["sidecar_user"])),
                "env": env[: len(DOWNWARD_ENV)],
                "volumeMounts": [*delivered, state(False)],
                "securityContext": {
                    "runAsUser": ENGINE_USER,
                    "runAsGroup": ENGINE_USER,
                    "allowPrivilegeEscalation": False,
                    "capabilities": {"drop": ["ALL"], "add": ["CHOWN", "FOWNER"]},
                    "seccompProfile": {"type": "RuntimeDefault"},
                },
            },
            {
                "name": "runtime-check",
                "image": plan["image"],
                "command": command(
                    "runtime-check", f"{settings['runtime_check_seconds']:g}", *probe
                ),
                "env": env,
                "resources": resources,
                "volumeMounts": [*serving, state(False)],
                # A refused check's reason is its termination message, which engine-start reports.
                "terminationMessagePolicy": "FallbackToLogsOnError",
                **security,
            },
        ],
        "containers": [
            {
                "name": "engine",
                "image": plan["image"],
                "command": command("serve", credential_variables(plan), *plan["args"]),
                "env": env,
                "ports": [
                    {"name": "http", "containerPort": urlsplit(plan["endpoint"]).port},
                    {"name": "kv-side-channel", "containerPort": plan["side_channel_port"]},
                ],
                "resources": resources,
                "volumeMounts": [*serving, engine_volume, state(True)],
                **security,
            },
            sidecar(plan, [hooks, model, *events, engine_volume, state(False)]),
        ],
        "volumes": [
            {"name": "narwhal-hooks", "configMap": {"name": hooks_map, "defaultMode": 0o444}},
            {"name": "narwhal-pod", "configMap": {"name": steps_map, "defaultMode": 0o444}},
            {"name": "model", **settings["model_volume"]},
            {"name": LAUNCH_VOLUME, "configMap": {"name": launch_map, "defaultMode": 0o444}},
            # The pod's records and the sidecar's evidence last as long as the pod.
            {"name": EVIDENCE_VOLUME, "emptyDir": {}},
            {"name": "cache", "emptyDir": {}},
            {"name": "shm", "emptyDir": {"medium": "Memory"}},
            *([{"name": "kv-events", "emptyDir": {}}] if plan["kv_events"] is not None else []),
            {"name": "narwhal-engine", "emptyDir": {"sizeLimit": ENGINE_VOLUME_LIMIT}},
            {
                "name": "narwhal-api",
                "projected": {
                    "defaultMode": 0o444,
                    "sources": [
                        {
                            "serviceAccountToken": {
                                "path": "token",
                                "expirationSeconds": TOKEN_SECONDS,
                            }
                        },
                        {
                            "configMap": {
                                "name": "kube-root-ca.crt",
                                "items": [{"key": "ca.crt", "path": "ca.crt"}],
                            }
                        },
                        {
                            "downwardAPI": {
                                "items": [
                                    {
                                        "path": "namespace",
                                        "fieldRef": {"fieldPath": "metadata.namespace"},
                                    }
                                ]
                            }
                        },
                    ],
                },
            },
        ],
    }


def sidecar_env(plan: dict) -> list[dict]:
    """Return the sidecar's downward API values.

    For an engine with a key, they include the key from its Secret in `API_KEY_ENV`.
    """
    env: list[dict] = [
        {"name": name, "valueFrom": {"fieldRef": {"fieldPath": field}}}
        for name, field in SIDECAR_ENV
    ]
    secret = plan["kubernetes"].get("api_key_secret")
    if secret is not None:
        env.append({"name": API_KEY_ENV, "valueFrom": {"secretKeyRef": dict(secret)}})
    return env


def sidecar(plan: dict, mounts: list[dict]) -> dict:
    """Return the attestation sidecar container, which runs in the Narwhal image."""
    user = plan["kubernetes"]["sidecar_user"]
    group = plan["kubernetes"]["sidecar_group"]
    launch = {"name": LAUNCH_VOLUME, "mountPath": str(LAUNCH_MOUNT), "readOnly": True}
    account = {"name": "narwhal-api", "mountPath": str(SERVICE_ACCOUNT), "readOnly": True}
    return {
        "name": SIDECAR,
        "image": plan["kubernetes"]["sidecar_image"],
        "command": [
            "python3",
            "-I",
            "-m",
            "narwhal.deployment.attestation_contract.cli",
            "serve",
            "--run",
            str(LAUNCH_MOUNT),
            "--pod-evidence",
            str(pod.STATE),
        ],
        "env": sidecar_env(plan),
        "ports": [{"name": "attestation", "containerPort": plan["attestation_port"]}],
        "volumeMounts": [*mounts, launch, account],
        "securityContext": {
            "runAsUser": user,
            "runAsGroup": group,
            "runAsNonRoot": True,
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
            "seccompProfile": {"type": "RuntimeDefault"},
        },
    }


def access_objects(plan: dict) -> dict:
    """Return the service account the sidecar runs as, and the Role and RoleBinding for it."""
    account = plan["kubernetes"]["service_account"]
    role = f"{account}-pod-reader"
    return {
        "serviceAccount": {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {"name": account},
            "automountServiceAccountToken": False,
        },
        "role": {
            "apiVersion": RBAC_API,
            "kind": "Role",
            "metadata": {"name": role},
            "rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]}],
        },
        # A service account subject without a namespace names one in the binding's namespace.
        "roleBinding": {
            "apiVersion": RBAC_API,
            "kind": "RoleBinding",
            "metadata": {"name": role},
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": role},
            "subjects": [{"kind": "ServiceAccount", "name": account}],
        },
    }


def write_manifests(run: Path, plan: dict, probe: list[str]) -> None:
    """Write kubernetes.json from a prepared launch directory."""
    plan_sha256 = digest(run / "launch.json")
    hooks = {path.name: path.read_text() for path in sorted((run / "hook").iterdir())}
    steps = {name: path.read_text() for name, path in sorted(pod_files(plan).items())}
    pinned = delivered_files(plan, plan_sha256)
    for root, data in ((HOOK_MOUNT, hooks), (str(pod.TOOLS), steps)):
        observed = {name: hashlib.sha256(text.encode()).hexdigest() for name, text in data.items()}
        if observed != pinned[root]:
            raise ValueError(f"the files for {root} differ from the launch plan")
    launch = {name: (run / name).read_text() for name in LAUNCH_FILES}
    # The pod-step ConfigMap's name follows its content, so engines of one release share it.
    maps = (
        f"{plan['name']}-hooks",
        f"narwhal-pod-{json_digest(steps)[:12]}",
        f"{plan['name']}-launch",
    )
    manifests = {
        "plan_sha256": plan_sha256,
        "configMaps": [
            config_map(maps[0], hooks),
            config_map(maps[1], steps),
            config_map(maps[2], launch),
        ],
        "podSpec": pod_spec(run, plan, probe, maps),
        **access_objects(plan),
    }
    write_private(run / MANIFESTS, json.dumps(manifests, indent=2) + "\n")


def read_record(path: Path) -> tuple[str, dict]:
    text = path.read_text()
    record = json.loads(text)
    if not isinstance(record, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return text, record


def check(run: Path, plan: dict, evidence: Path) -> None:
    """Check an engine pod's records against its plan, and write checked.json.

    The check reads records, not the pod, so it accepts a pod that ran this plan and then stopped.
    """
    if (run / "checked.json").exists():
        require_checked(run, plan)
    names = (pod.CHECKPOINT_RECORD, pod.RUNTIME_RECORD)
    read = {name: read_record(evidence / name) for name in names}
    records = {name: record for name, (_, record) in read.items()}
    plan_sha256 = digest(run / "launch.json")
    uids = set()
    for name, record in records.items():
        uid = record.get("pod_uid")
        if not isinstance(uid, str) or not re.fullmatch(UID, uid):
            raise ValueError(f"{evidence / name} names no pod UID")
        if record.get("plan_sha256") != plan_sha256:
            raise ValueError(f"the engine pod ran another launch plan; inspect {evidence / name}")
        uids.add(uid)
    if len(uids) != 1:
        raise ValueError(f"the records in {evidence} come from more than one pod")
    [uid] = uids
    directory = run / POD_RECORDS / uid
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    kept = {}
    for name, (text, _) in read.items():
        stem = name.removesuffix(".json")
        kept[name] = directory / f"{stem}-{hashlib.sha256(text.encode()).hexdigest()[:16]}.json"
        write_once(kept[name], text, f"{kept[name]} differs from its own digest")
    files = delivered_files(plan, plan_sha256)
    for name, record in records.items():
        where = f"inspect {kept[name]}"
        if record.get("files") != files:
            raise ValueError(f"the engine pod's delivered files differ from the plan; {where}")
        if "error" in record:
            raise ValueError(f"engine pod {name.removesuffix('.json')}: {record['error']}; {where}")
    nodes = {record.get("node") for record in records.values()}
    node = next(iter(nodes))
    if len(nodes) != 1 or not isinstance(node, str) or not node:
        raise ValueError(f"the records name more than one node; inspect {directory}")
    model = records[pod.CHECKPOINT_RECORD]
    if model.get("model_tree_sha256") != plan["model_tree_sha256"]:
        raise ValueError(
            "the engine pod's model files differ from the launch plan; "
            f"inspect {kept[pod.CHECKPOINT_RECORD]}"
        )
    if not re.fullmatch(r"[0-9a-f]{64}", str(model.get("status_sha256"))):
        raise ValueError(
            "the checkpoint record holds no model file status; start the pod with this "
            f"release's pod steps, and inspect {kept[pod.CHECKPOINT_RECORD]}"
        )
    runtime = records[pod.RUNTIME_RECORD]
    log = kept[pod.RUNTIME_RECORD].relative_to(run)
    if runtime.get("returncode") != 0 or not isinstance(runtime.get("stdout"), str):
        detail = str(runtime.get("stderr") or "").strip().splitlines()
        raise ValueError(
            f"engine pod runtime check exited {runtime.get('returncode')}: "
            f"{detail[-1] if detail else 'empty stderr'}; inspect {run / log}"
        )
    device = runtime.get("transfer_device")
    if plan["kubernetes"]["hca"] is None:
        # A ucx_tcp pod holds no HCA, and sends KV through the interface its plan names.
        if device != pod.network_device(plan):
            raise ValueError(
                f"the runtime record's transfer devices differ from the plan's "
                f"{plan['kubernetes']['net_devices']}; inspect {run / log}"
            )
    elif (
        not isinstance(device, dict)
        or set(device) != {"verbs_device", "hca", "port", "ucx_net_devices"}
        or device["ucx_net_devices"] != f"{device['hca']}:{device['port']}"
    ):
        raise ValueError(f"the runtime record names no allocated HCA; inspect {run / log}")
    elif (device["hca"], device["port"]) != (
        plan["kubernetes"]["hca"],
        plan["kubernetes"]["hca_port"],
    ):
        raise ValueError(
            f"the runtime record's HCA {device['ucx_net_devices']} differs from the plan's; "
            f"inspect {run / log}"
        )
    context = check_context(
        run, plan, str(log), read_env(run / "container.env"), model_metadata=False
    )
    judged = judge(context, runtime["stdout"])
    if runtime.get("verdict") != judged:
        raise ValueError(
            f"the engine pod's verdict differs from this check of its output; inspect {run / log}"
        )
    identity = {
        "backend": "kubernetes",
        # The image the pod specification names. The check does not observe the running image.
        "planned_image": plan["image"],
        "pod_uid": uid,
        "node": node,
        "transfer_device": device,
        # The status of the model files the checkpoint step hashed, for the sidecar to compare.
        "model_status_sha256": model["status_sha256"],
    }
    finish_check(context, judged, identity)
