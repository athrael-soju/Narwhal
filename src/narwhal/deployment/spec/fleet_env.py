"""Conversion between a NarwhalFleet spec and the deploy variables, with the checks it needs."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..capacity import fabric_budget
from ..launch_engine.kubernetes import (
    API_KEY_SECRET_ENV,
    GPU_RESOURCE_ENV,
    MODEL_VOLUME_ENV,
    MODEL_VOLUME_SOURCES,
    RDMA_RESOURCE_ENV,
    RUNTIME_CLASS_ENV,
)
from . import router_settings
from .fleet_resource.crd import block, canonical, with_defaults
from .fleet_resource.engines import PORT_FIELDS, default_ports
from .fleet_resource.identity import (
    ATTESTATION_PATH,
    CONTROL_TOKEN_SECRET_ENV,
    ENGINE_SERVICE,
    FABRIC_IMAGE_ENV,
    FETCH_FIELDS,
    FETCH_VARIABLES,
    FLEET_UID_ENV,
    GPU_IDS_ENTRY,
    GPUS_PER_ENGINE_ENV,
    HAPROXY_ENV,
    HAPROXY_IMAGE_ENV,
    KIND,
    LAUNCH_REFUSED,
    MODEL_MOUNT,
    MODEL_TOKEN_SECRET_ENV,
    NAME,
    NAMESPACE_ENV,
    NODE_COUNT_ENV,
    NODE_SELECTOR_ENV,
    ROUTERS_ENV,
    SHARED_SECRET,
    STATE_CLAIM_ENV,
    TIMEOUT_ENV,
    TOLERATIONS_ENV,
)
from .fleet_resource.patterns import CONTROL, DOT_SEGMENT, HOST_PATH_REFUSED, NORMALISED
from .fleet_resource.schema import SCHEMA
from .inputs import CALIBRATION, MARGIN, PROFILE, SLO

_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
}


def structural_problems(
    value: Any, schema: Mapping[str, Any] = SCHEMA, path: str = ""
) -> list[str]:
    """Return what the schema's structure refuses in `value`, by field."""
    where = path or "the fleet"
    kind = schema.get("type")
    if kind is not None:
        valid = isinstance(value, _TYPES[kind]) and not (
            kind == "integer" and isinstance(value, bool)
        )
        if not valid:
            return [f"{where} must be {'an' if kind[0] in 'aeiou' else 'a'} {kind}"]
    problems: list[str] = []
    if isinstance(value, dict):
        properties = schema.get("properties")
        extra = schema.get("additionalProperties")
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            problems.append(f"{where} holds at most {schema['maxProperties']} entries")
        problems.extend(
            f"set {path + '.' if path else ''}{name}"
            for name in schema.get("required") or []
            if name not in value
        )
        for name, item in value.items():
            child_path = f"{path}.{name}" if path else str(name)
            if properties is not None and name in properties:
                problems.extend(structural_problems(item, properties[name], child_path))
            elif isinstance(extra, Mapping):
                problems.extend(structural_problems(item, extra, child_path))
            elif properties is not None:
                problems.append(f"{child_path} is no field of a {KIND}")
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            problems.append(f"{where} needs at least {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            problems.append(f"{where} holds at most {schema['maxItems']} items")
        keys = schema.get("x-kubernetes-list-map-keys") or []
        seen: set[tuple] = set()
        for index, item in enumerate(value):
            problems.extend(structural_problems(item, schema["items"], f"{path}[{index}]"))
            if keys and isinstance(item, dict):
                found = tuple(json.dumps(item.get(key)) for key in keys)
                if found in seen:
                    problems.append(f"{path}[{index}] repeats {', '.join(keys)} of an earlier item")
                seen.add(found)
    elif isinstance(value, str):
        if len(value) > schema.get("maxLength", len(value)):
            problems.append(f"{where} holds at most {schema['maxLength']} characters")
        if len(value) < schema.get("minLength", 0):
            problems.append(f"{where} holds at least {schema['minLength']} characters")
        # As the API server's RE2 reads it: `$` is the end of the text, not a place before
        # a final newline.
        pattern = re.sub(r"(?<!\\)\$$", r"\\Z", schema.get("pattern", ""))
        if "pattern" in schema and not re.search(pattern, value):
            problems.append(f"{where}: {value!r} is not of the form the field takes")
        if "enum" in schema and value not in schema["enum"]:
            problems.append(f"{where} must be one of {', '.join(schema['enum'])}")
    elif isinstance(value, int) and not isinstance(value, bool):
        low, high = schema.get("minimum"), schema.get("maximum")
        if (low is not None and value < low) or (high is not None and value > high):
            problems.append(f"{where} must lie from {low} to {high}")
    return problems


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _set(env: dict[str, str], name: str, block: Mapping[str, Any], field: str) -> None:
    if block.get(field) is not None:
        env[name] = _text(block[field])


def _joined(env: dict[str, str], name: str, block: Mapping[str, Any], field: str) -> None:
    if isinstance(block.get(field), list):
        env[name] = ",".join(_text(item) for item in block[field])


def stage_timeout_env(stage: str) -> str:
    """Return the variable that holds one stage's limit, as `stages.run` reads it."""
    return "NARWHAL_STAGE_" + re.sub(r"[^A-Z0-9]", "_", stage.upper()) + "_TIMEOUT_SECONDS"


def normalised(path: str) -> bool:
    """Return whether `path` is absolute with no empty, `.`, `..` or control-character segment."""
    return bool(re.fullmatch(NORMALISED, path)) and not re.search(DOT_SEGMENT, path)


STATE_EXPORTS = "stateExports"


@dataclass(frozen=True)
class VolumePolicy:
    """The admin's allow-lists for a fleet's model volume, as the chart's values give them."""

    sources: tuple[str, ...] = ("persistentVolumeClaim",)
    host_path_prefixes: tuple[str, ...] = ()
    nfs_servers: tuple[str, ...] = ()
    csi_drivers: tuple[str, ...] = ()
    nfs_path_prefixes: tuple[str, ...] = ()
    state_exports: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        unknown = sorted(set(self.sources) - set(MODEL_VOLUME_SOURCES))
        if unknown:
            raise ValueError(f"modelVolumeSources: {', '.join(unknown)} is no model volume source")
        for name, prefixes in (
            ("modelHostPathPrefixes", self.host_path_prefixes),
            ("modelNfsPathPrefixes", self.nfs_path_prefixes),
        ):
            for prefix in prefixes:
                if not normalised(prefix):
                    raise ValueError(f"{name}: {prefix!r} is not a normalised absolute path")

    @classmethod
    def from_values(cls, values: Mapping[str, Any]) -> VolumePolicy:
        """Return the policy the narwhal chart's values set, with the chart's defaults."""
        default = cls()
        return cls(
            tuple(values.get("modelVolumeSources", default.sources)),
            tuple(values.get("modelHostPathPrefixes", ())),
            tuple(values.get("modelNfsServers", ())),
            tuple(values.get("modelCsiDrivers", ())),
            tuple(values.get("modelNfsPathPrefixes", ())),
            tuple((str(server), str(path)) for server, path in values.get(STATE_EXPORTS, ())),
        )


def _unescaped(field: str) -> str:
    r"""Return a mountinfo field with its octal escapes, such as \040 for a space, decoded."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _host(server: str) -> str:
    return server.strip("[]").lower()


def state_exports(mountinfo: str, mount_point: str) -> tuple[tuple[str, str], ...]:
    """Return the NFS export behind the mount at `mount_point`, as (server, path) pairs.

    The result is empty when the mount is not NFS.
    """
    found: list[str] | None = None
    for line in mountinfo.splitlines():
        fields = line.split()
        if "-" not in fields[6:]:
            continue
        if len(fields) > 4 and _unescaped(fields[4]) == mount_point:
            # A later mount at the same point hides an earlier one.
            found = fields
    if found is None:
        return ()
    tail = found[found.index("-", 6) + 1 :]
    if len(tail) < 2 or tail[0] not in ("nfs", "nfs4"):
        return ()
    source = _unescaped(tail[1])
    if source.startswith("["):
        server, _, path = source[1:].partition("]:")
    else:
        server, _, path = source.partition(":")
    if not server or not path.startswith("/"):
        return ()
    servers = {_host(server)}
    for option in (tail[2] if len(tail) > 2 else "").split(","):
        if option.startswith("addr="):
            servers.add(_host(option.removeprefix("addr=")))
    paths = {_path_of(path)}
    root = _unescaped(found[3])
    if root not in ("", "/"):
        paths.add(_path_of(path, root))
    return tuple(sorted((s, p) for s in servers for p in paths))


def _path_of(*parts: str) -> str:
    """Return the absolute path of `parts` joined, with empty segments dropped."""
    segments = [segment for part in parts for segment in part.split("/") if segment]
    return "/" + "/".join(segments)


def _overlaps(path: str, other: str) -> bool:
    """Whether one path is, holds or lies in the other, by whole segments."""
    if path == other or "/" in (path, other):
        return True
    return path.startswith(other + "/") or other.startswith(path + "/")


def _check_state_exports(field: str, server: str, path: str, policy: VolumePolicy) -> None:
    """Refuse an NFS location that is, holds or lies in the state volume's export."""
    for state_server, state_path in policy.state_exports:
        if _host(server) == state_server and _overlaps(path, state_path):
            raise ValueError(
                f"{field}: {server}:{path} is, holds or lies in {state_server}:{state_path}, "
                "the export behind the state volume; serve the model from other storage"
            )


def check_model_volume(fleet: Mapping[str, Any], policy: VolumePolicy) -> None:
    """Refuse a fleet whose model volume the admin's `policy` does not allow."""
    source = block(block(block(fleet, "spec"), "engines"), "modelVolume")
    if len(source) != 1 or next(iter(source)) not in MODEL_VOLUME_SOURCES:
        raise ValueError(
            "engines.modelVolume: set exactly one of " + ", ".join(MODEL_VOLUME_SOURCES)
        )
    [(kind, settings)] = source.items()
    settings = settings if isinstance(settings, Mapping) else {}
    if kind not in policy.sources:
        raise ValueError(
            f"engines.modelVolume.{kind}: the cluster admin allows only "
            f"{', '.join(policy.sources) or 'no source'} in modelVolumeSources"
        )
    if kind == "hostPath":
        _check_host_path(str(settings.get("path", "")), policy.host_path_prefixes)
    elif kind == "nfs":
        server, path = str(settings.get("server", "")), str(settings.get("path", ""))
        if server not in policy.nfs_servers:
            raise ValueError(f"engines.modelVolume.nfs.server: {server} is not in modelNfsServers")
        _check_nfs_path(path, policy.nfs_path_prefixes)
        _check_state_exports("engines.modelVolume.nfs", server, path, policy)
    elif kind == "csi":
        if settings.get("driver") not in policy.csi_drivers:
            raise ValueError(
                f"engines.modelVolume.csi.driver: {settings.get('driver')} is not in "
                "modelCsiDrivers"
            )
        attributes = settings.get("volumeAttributes")
        attributes = attributes if isinstance(attributes, Mapping) else {}
        if "server" in attributes and "share" in attributes:
            share = [str(attributes["share"]), str(attributes.get("subDir", ""))]
            if any(segment in (".", "..") for part in share for segment in part.split("/")):
                raise ValueError(
                    "engines.modelVolume.csi.volumeAttributes: share and subDir must hold no "
                    ". or .. segment"
                )
            _check_state_exports(
                "engines.modelVolume.csi.volumeAttributes",
                str(attributes["server"]),
                _path_of(*share),
                policy,
            )


def _check_nfs_path(path: str, prefixes: Sequence[str]) -> None:
    """Refuse a model NFS path unless it is normalised and at or below one of `prefixes`."""
    if not normalised(path):
        raise ValueError(
            f"engines.modelVolume.nfs.path: {path!r} is not a normalised absolute path"
        )
    if not prefixes:
        raise ValueError(
            "engines.modelVolume.nfs: nfs is off; the cluster admin turns it on by listing the "
            "directories models are exported from in modelNfsPathPrefixes"
        )
    if not any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes):
        raise ValueError(f"engines.modelVolume.nfs.path: {path} lies outside modelNfsPathPrefixes")


def _check_host_path(path: str, prefixes: Sequence[str]) -> None:
    """Refuse a model hostPath unless it is normalised, allowed and below a prefix."""
    if not normalised(path):
        raise ValueError(
            f"engines.modelVolume.hostPath.path: {path!r} is not a normalised absolute path"
        )
    if re.search(HOST_PATH_REFUSED, path):
        raise ValueError(
            f"engines.modelVolume.hostPath.path: {path} is or lies in a system, kubelet or "
            "container runtime directory"
        )
    if not prefixes:
        raise ValueError(
            "engines.modelVolume.hostPath: hostPath is off; the cluster admin turns it on by "
            "listing prefixes in modelHostPathPrefixes"
        )
    if not any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes):
        raise ValueError(
            f"engines.modelVolume.hostPath.path: {path} lies outside modelHostPathPrefixes"
        )


def model_volume(spec: Mapping[str, Any]) -> dict:
    """Return the model volume source of an engines block that `check_model_volume` allowed."""
    [(kind, settings)] = block(spec, "modelVolume").items()
    settings = dict(settings) if isinstance(settings, Mapping) else {}
    if kind == "hostPath":
        settings["type"] = "Directory"
    else:
        settings["readOnly"] = True
    return {kind: settings}


def node_ports(engines: Mapping[str, Any], engine: int) -> dict[str, Any]:
    """Return the ports engine `engine` (from 1) takes: its own, the fleet's, or the defaults."""
    nodes = engines.get("nodes") or []
    own = block(nodes[engine - 1], "ports") if engine <= len(nodes) else {}
    return {**default_ports(engine), **block(engines, "ports"), **own}


def check_router_margin(fleet: Mapping[str, Any], picker_margin: float) -> None:
    """Refuse routers that fence earlier than the endpoint picker stops picking them."""
    routers = block(block(fleet, "spec"), "routers")
    margin = router_settings.lease_safety_margin([str(a) for a in routers.get("args") or ()])
    if margin > picker_margin:
        raise ValueError(
            f"routers.args: --lease-safety-margin {margin:g} exceeds the endpoint picker's "
            f"{picker_margin:g}, the narwhal chart's gateway.endpointPicker.leaseSafetyMargin, "
            "so the picker would keep sending requests to a holder that has fenced itself; "
            "give the routers a margin no larger than the picker's"
        )


def gpu_ids_problems(engines: Mapping[str, Any]) -> list[str]:
    """Return a problem for each GPU IDs launch entry whose count is not `gpusPerEngine`."""
    per = engines.get("gpusPerEngine")
    if per is None:
        return []
    problems = []
    for item in engines.get("launch") or []:
        name = str(item.get("name", ""))
        ids = [part for part in str(item.get("value", "")).split(",") if part.strip()]
        if re.fullmatch(GPU_IDS_ENTRY, name) and len(ids) != per:
            problems.append(
                f"the spec.engines.launch entry {name} names {len(ids)} "
                f"{'GPU' if len(ids) == 1 else 'GPUs'} and spec.engines.gpusPerEngine is {per}: "
                f"give the entry {per} GPU IDs, or leave it out"
            )
    return problems


def spec_env(
    fleet: Mapping[str, Any],
    *,
    state_claim: str,
    policy: VolumePolicy,
    picker_margin: float | None = None,
) -> dict[str, str]:
    """Return the variables `kubernetes_target.inputs()` reads, from a `NarwhalFleet` object.

    Raise `ValueError` for a fleet with another name, or for a value that the launch, model volume,
    router margin or key checks refuse.
    """
    metadata = block(fleet, "metadata")
    if metadata.get("name") != NAME:
        raise ValueError(f"a namespace holds one {KIND}, and it is named {NAME}")
    fleet = with_defaults(fleet)
    spec = block(fleet, "spec")
    engines = block(spec, "engines")
    refused = sorted(
        str(item.get("name"))
        for item in engines.get("launch") or []
        if not re.fullmatch(r"NARWHAL_[A-Z0-9_]+", str(item.get("name")))
        or re.fullmatch(LAUNCH_REFUSED, str(item.get("name")))
    )
    if refused:
        raise ValueError(f"engines.launch: the fleet sets or refuses {', '.join(refused)}")
    env = {str(item["name"]): _text(item.get("value", "")) for item in engines.get("launch") or []}
    namespace = str(metadata.get("namespace", ""))
    env[NAMESPACE_ENV] = namespace
    env[FLEET_UID_ENV] = str(metadata.get("uid", ""))
    env[STATE_CLAIM_ENV] = state_claim

    images = block(spec, "images")
    _set(env, HAPROXY_IMAGE_ENV, images, "haproxy")
    _set(env, FABRIC_IMAGE_ENV, images, "host")

    _set(env, "NARWHAL_ENGINE_IMAGE", engines, "image")
    model = block(engines, "model")
    _set(env, "NARWHAL_ENGINE_MODEL_NAME", model, "name")
    _set(env, "NARWHAL_MODEL_TREE_SHA256", model, "treeSha256")
    if model.get("file"):
        env["NARWHAL_MODEL_PATH"] = f"{MODEL_MOUNT}/{model['file']}"
    _set(env, "NARWHAL_MODEL_SHA256", model, "fileSha256")
    fetch = block(model, "fetch")
    for name, field in FETCH_FIELDS.items():
        _set(env, name, fetch, field)
    token_secret = block(fetch, "tokenSecret")
    if token_secret:
        env[MODEL_TOKEN_SECRET_ENV] = (
            f"{token_secret.get('name', '')}/{token_secret.get('key', '')}"
        )
    if "modelVolume" in engines:
        check_model_volume(fleet, policy)
        env[MODEL_VOLUME_ENV] = json.dumps(model_volume(engines), sort_keys=True)
    resources = block(engines, "resources")
    _set(env, GPU_RESOURCE_ENV, resources, "gpu")
    _set(env, RDMA_RESOURCE_ENV, resources, "rdma")
    _set(env, RUNTIME_CLASS_ENV, resources, "runtimeClassName")
    ports = block(engines, "ports")
    for field, name in PORT_FIELDS:
        _set(env, f"NARWHAL_{name}", ports, field)
    _set(env, "NARWHAL_FABRIC_INTERFACE", engines, "fabricInterface")
    shared_rdma = block(engines, "rdma")
    _set(env, "NARWHAL_RDMA_GID_INDEX", shared_rdma, "gidIndex")
    _set(env, "NARWHAL_RDMA_ROCE_MODE", shared_rdma, "roceMode")
    secret = block(engines, "apiKeySecret")
    if secret:
        env[API_KEY_SECRET_ENV] = f"{secret.get('name', '')}/{secret.get('key', '')}"
    _set(env, NODE_COUNT_ENV, engines, "nodeCount")
    if "nodeSelector" in engines:
        env[NODE_SELECTOR_ENV] = canonical(engines["nodeSelector"]).decode()
    if "tolerations" in engines:
        env[TOLERATIONS_ENV] = canonical(engines["tolerations"]).decode()
    if problems := gpu_ids_problems(engines):
        raise ValueError("; ".join(problems))
    _set(env, GPUS_PER_ENGINE_ENV, engines, "gpusPerEngine")
    for n, node in enumerate(engines.get("nodes") or [], start=1):
        role = f"engine-{n}"
        prefix = f"NARWHAL_NODE_{n}_"
        _set(env, prefix + "KUBERNETES_NODE", node, "node")
        _set(env, prefix + "FABRIC_INTERFACE", node, "fabricInterface")
        rdma = block(node, "rdma")
        _set(env, prefix + "RDMA_GID_INDEX", rdma, "gidIndex")
        _set(env, prefix + "RDMA_ROCE_MODE", rdma, "roceMode")
        own = block(node, "ports")
        for field, name in PORT_FIELDS:
            _set(env, prefix + name, own, field)
        resolved = node_ports(engines, n)
        for field, name in PORT_FIELDS:
            if field not in own and field not in ports:
                env[prefix + name] = _text(resolved[field])
        host = f"{role}.{ENGINE_SERVICE}.{namespace}.svc"
        if resolved.get("engine") is not None:
            env[prefix + "URL"] = f"http://{host}:{resolved['engine']}"
        if resolved.get("attestation") is not None:
            env[prefix + "ATTESTATION_URL"] = f"http://{host}:{resolved['attestation']}" + (
                ATTESTATION_PATH
            )

    slo = block(spec, "slo")
    for name, field in zip(SLO, ("ttftS", "tpotS", "routerOverheadS"), strict=True):
        _set(env, name, slo, field)
    _set(env, MARGIN, spec, "firstTokenMarginS")
    env.update(router_settings.env(spec))
    profiling = block(spec, "profiling")
    for name, field in zip(
        PROFILE[:3], ("prefillLens", "decodeInputLens", "decodeConcurrency"), strict=True
    ):
        _joined(env, name, profiling, field)
    _set(env, PROFILE[3], profiling, "warmupRequests")
    calibration = block(spec, "calibration")
    _joined(env, CALIBRATION[0], calibration, "inputTokens")
    _set(env, CALIBRATION[1], calibration, "samples")
    _set(env, CALIBRATION[2], calibration, "observationTimeoutS")
    fabric_block = block(spec, "fabric")
    workload = block(fabric_block, "workload")
    for (_, name, _), field in zip(
        fabric_budget.WORKLOAD,
        ("promptTokens", "handoffsPerS", "burst", "transferBudgetS", "headroom"),
        strict=True,
    ):
        _set(env, name, workload, field)
    _set(env, fabric_budget.TEST_PORT, fabric_block, "testPort")

    if picker_margin is not None:
        check_router_margin(fleet, picker_margin)
    if "routers" in spec:
        env[ROUTERS_ENV] = canonical(spec["routers"]).decode()
    token = block(spec, "controlTokenSecret")
    if token:
        env[CONTROL_TOKEN_SECRET_ENV] = f"{token.get('name', '')}/{token.get('key', '')}"
        if env[CONTROL_TOKEN_SECRET_ENV] == env.get(API_KEY_SECRET_ENV):
            raise ValueError(SHARED_SECRET)
    if "haproxy" in spec:
        env[HAPROXY_ENV] = canonical(spec["haproxy"]).decode()
    timeouts = block(spec, "timeouts")
    _set(env, TIMEOUT_ENV, timeouts, "defaultSeconds")
    for stage, seconds in block(timeouts, "stages").items():
        env[stage_timeout_env(stage)] = _text(seconds)
    controlled = sorted(name for name, value in env.items() if re.search(CONTROL, value))
    if controlled:
        raise ValueError(f"a control character reaches {', '.join(controlled)}")
    return env


# The fact of each variable `spec_env` gives, by the full name's pattern. `None` marks a
# variable that is no input. `kubernetes_target.inputs()` files every NARWHAL_ variable that
# it does not claim under `discovery`.
VARIABLE_FACTS: tuple[tuple[str, str | None], ...] = (
    (NAMESPACE_ENV, "cluster"),
    (NODE_COUNT_ENV, "cluster"),
    (NODE_SELECTOR_ENV, "cluster"),
    (TOLERATIONS_ENV, "cluster"),
    *((name, "model") for name in FETCH_VARIABLES),
    # Rotating the token changes no file, so its Secret is no input.
    (MODEL_TOKEN_SECRET_ENV, None),
    (FLEET_UID_ENV, "cluster"),
    (API_KEY_SECRET_ENV, "credential"),
    (CONTROL_TOKEN_SECRET_ENV, "control_credential"),
    (ROUTERS_ENV, "router"),
    (HAPROXY_ENV, "router"),
    # Only router-start runs HAProxy; the fabric image stays under discovery, whose interface
    # probe runs it.
    (HAPROXY_IMAGE_ENV, "router"),
    (fabric_budget.TEST_PORT, "fabric_test"),
    (r"NARWHAL_(NODE_[1-9][0-9]*_)?RDMA_(GID_INDEX|ROCE_MODE)", "fabric_test"),
    *((name, "fabric_workload") for _, name, _ in fabric_budget.WORKLOAD),
    *((name, "slo") for name in SLO),
    (MARGIN, "deadline_margin"),
    (router_settings.ENV, "slo"),
    *((name, "profiling") for name in PROFILE),
    *((name, "calibration") for name in CALIBRATION),
    (r"NARWHAL_STAGE_([A-Z0-9_]+_)?TIMEOUT_SECONDS", None),
    (r"NARWHAL_[A-Z0-9_]+", "discovery"),
)


def variable_fact(name: str) -> str | None:
    """Return the fact a `spec_env` variable belongs to, from the first matching row."""
    for pattern, fact in VARIABLE_FACTS:
        if re.fullmatch(pattern, name):
            return fact
    raise ValueError(f"{name} is no variable of a fleet")


NODE_FIELDS = {
    "KUBERNETES_NODE": "node",
    "FABRIC_INTERFACE": "fabricInterface",
    "RDMA_GID_INDEX": "rdma.gidIndex",
    "RDMA_ROCE_MODE": "rdma.roceMode",
    **{name: f"ports.{field}" for field, name in PORT_FIELDS},
}


SHARED_FIELDS = {
    **{
        name.removeprefix("NARWHAL_"): f"spec.engines.model.fetch.{field}"
        for name, field in FETCH_FIELDS.items()
    },
    "ENGINE_IMAGE": "spec.engines.image",
    "ENGINE_MODEL_NAME": "spec.engines.model.name",
    "MODEL_TREE_SHA256": "spec.engines.model.treeSha256",
    "FABRIC_INTERFACE": "spec.engines.fabricInterface",
    "RDMA_GID_INDEX": "spec.engines.rdma.gidIndex",
    "RDMA_ROCE_MODE": "spec.engines.rdma.roceMode",
    **{name: f"spec.engines.ports.{field}" for field, name in PORT_FIELDS},
}


# A deployment variable that a message names. If the message already names the variable as a
# launch entry, the variable stays as it is, so neither rewrite names the entry twice.
VARIABLE = re.compile(
    r"(?<!spec\.engines\.launch entry )"
    r"\bNARWHAL_(?:NODE_([1-9][0-9]*)_)?([A-Z][A-Z0-9_]*[A-Z0-9])\b"
)


_EITHER = re.compile(r"\bNARWHAL_([A-Z][A-Z0-9_]*[A-Z0-9]) or NARWHAL_NODE_([1-9][0-9]*)_\1\b")


def _launch(name: str) -> bool:
    """Whether `name` is a variable spec.engines.launch may set."""
    return re.fullmatch(LAUNCH_REFUSED, name) is None


def _field(node: str | None, name: str) -> str | None:
    if node is not None and name in NODE_FIELDS:
        return f"spec.engines.nodes[{int(node) - 1}].{NODE_FIELDS[name]}"
    if node is None and name in SHARED_FIELDS:
        return SHARED_FIELDS[name]
    if node is None and name in NODE_FIELDS:
        return f"spec.engines.nodes[].{NODE_FIELDS[name]}"
    variable = f"NARWHAL_{f'NODE_{node}_' if node else ''}{name}"
    return f"the spec.engines.launch entry {variable}" if _launch(variable) else None


def fleet_terms(message: str) -> str:
    """Return `message` with each deployment variable it names replaced by its field."""

    def either(match: re.Match[str]) -> str:
        name, node = match[1], match[2]
        if name in NODE_FIELDS:
            return str(_field(node, name))
        variable = f"NARWHAL_{name}"
        if _launch(variable):
            return f"the spec.engines.launch entry {variable} or NARWHAL_NODE_{node}_{name}"
        return match[0]

    def one(match: re.Match[str]) -> str:
        return _field(match[1], match[2]) or match[0]

    found = list(_EITHER.finditer(message))
    out = []
    for index, match in enumerate(found):
        text = message[(found[index - 1].end() if index else 0) : match.start()]
        out.append(VARIABLE.sub(one, text))
        out.append(either(match))
    out.append(VARIABLE.sub(one, message[found[-1].end() if found else 0 :]))
    return "".join(out)
