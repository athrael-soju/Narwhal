"""Release images, chart values and the rollout state of the fleet's workloads."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from narwhal.contracts import canonical_digest
from narwhal.runtime.lease import holder_router

from ..launch_engine.kubernetes import (
    API_KEY_SECRET_ENV,
    SIDECAR_IMAGE_ENV,
)
from ..spec import fleet_resource, release_manifest
from ..spec.fleet_env import VolumePolicy, spec_env
from ..spec.fleet_resource import (
    CONTROL_TOKEN_SECRET_ENV,
    ENGINE_KEY_SECRET,
    FABRIC_IMAGE_ENV,
    HAPROXY_IMAGE_ENV,
    ROUTER_TOKEN_SECRET,
)
from . import objects as kubernetes_objects
from .inputs import (
    ENGINE_ACCOUNT,
    RUN_AS_GROUP,
    RUN_AS_USER,
    SIDECAR_USER,
    engine_backend_name,
)
from .inputs import inputs as inputs

STUCK = "ProgressDeadlineExceeded"


SPEC_ANNOTATION = fleet_resource.qualified("spec-sha256")


def settings_env(fleet: Mapping[str, Any], settings: Mapping[str, Any]) -> dict[str, str]:
    """Return the variables `inputs()` reads, from a NarwhalFleet and the controller's settings."""
    policy = VolumePolicy.from_values(settings)
    picker = settings.get("pickerLeaseSafetyMargin")
    env = spec_env(
        fleet,
        state_claim=str(settings["stateClaim"]),
        policy=policy,
        picker_margin=None if picker is None else float(picker),
    )
    env[ENGINE_ACCOUNT] = str(settings["engineServiceAccount"])
    if settings.get("image"):
        env[SIDECAR_IMAGE_ENV] = str(settings["image"])
    release = release_images(fleet, settings)
    if release is not None:
        haproxy, host, engines = release
        env.setdefault(HAPROXY_IMAGE_ENV, haproxy)
        env.setdefault(FABRIC_IMAGE_ENV, host)
        controller_defaults(env, engines)
    else:
        env.setdefault(
            HAPROXY_IMAGE_ENV, str(settings.get("haproxyImage") or release_manifest.HAPROXY_IMAGE)
        )
        if settings.get("hostImage"):
            env.setdefault(FABRIC_IMAGE_ENV, str(settings["hostImage"]))
        controller_defaults(env, settings.get("engineImages") or {})
    if "sidecarUser" in settings:
        env[SIDECAR_USER] = str(settings["sidecarUser"])
    for name, variable in (("runAsUser", RUN_AS_USER), ("runAsGroup", RUN_AS_GROUP)):
        if name in settings:
            env[variable] = str(settings[name])
    return env


CHART_IMAGES = {
    "image": (release_manifest.NARWHAL, "images.narwhal"),
    "prometheusImage": ("prometheus", "monitoring.prometheus.image"),
    "grafanaImage": ("grafana", "monitoring.grafana.image"),
}


def image_digest(reference: str) -> str:
    """Return the sha256:<hex> digest a `<repository>@sha256:<hex>` reference pins."""
    return reference.rpartition("@")[2]


def release_images(
    fleet: Mapping[str, Any], settings: Mapping[str, Any]
) -> tuple[str, str, dict[str, str]] | None:
    """Return the HAProxy, narwhal-host and per-backend engine images of the pinned release.

    The result is None for a fleet whose `spec.release` pins none.
    """
    if release_manifest.pin(fleet) is None:
        return None
    data = settings.get("releaseManifest") or ""
    if not data:
        version = release_manifest.pin(fleet)[0]  # type: ignore[index]
        raise ValueError(
            f"spec.release pins release {version}, and the narwhal chart carries no release "
            "manifest; install it with --set-file releaseManifest=narwhal-release-manifest.json, "
            "the manifest whose SHA-256 is spec.release.manifestSha256"
        )
    try:
        manifest = release_manifest.resolve(fleet, fetcher=lambda version: str(data).encode())
    except release_manifest.ManifestError as error:
        raise ValueError(f"spec.release: {error}") from None
    assert manifest is not None
    for name, (entry, value) in CHART_IMAGES.items():
        found = settings.get(name)
        wanted = manifest.images[entry].digest
        if found and image_digest(str(found)) != wanted:
            raise ValueError(
                f"spec.release: release {manifest.version} names the {entry} image {wanted}, "
                f"but the narwhal chart's {value} is {found}; install the chart with the "
                "release's images, or a copy of each at the same digest"
            )
    engines = {backend: image.reference for backend, image in manifest.engines.items()}
    return manifest.reference("haproxy"), manifest.reference(release_manifest.HOST), engines


def secret_reference(secret: Mapping[str, str]) -> str:
    return f"{secret['name']}/{secret['key']}"


GENERATED = {
    CONTROL_TOKEN_SECRET_ENV: secret_reference(ROUTER_TOKEN_SECRET),
    API_KEY_SECRET_ENV: secret_reference(ENGINE_KEY_SECRET),
}


def controller_defaults(env: dict[str, str], engine_images: Mapping[str, Any]) -> None:
    """Set what the controller gives a fleet that leaves it out."""
    for name, reference in GENERATED.items():
        env.setdefault(name, reference)
    image = engine_images.get(engine_backend_name(env))
    if not env.get("NARWHAL_ENGINE_IMAGE") and isinstance(image, str) and image:
        env["NARWHAL_ENGINE_IMAGE"] = image


def generated_secrets(env: Mapping[str, str]) -> list[dict[str, str]]:
    """Return the Secrets the controller generates for this fleet: each one it names by default."""
    return [
        secret
        for name, secret in (
            (CONTROL_TOKEN_SECRET_ENV, ROUTER_TOKEN_SECRET),
            (API_KEY_SECRET_ENV, ENGINE_KEY_SECRET),
        )
        if env.get(name) == GENERATED[name]
    ]


def container(pod: Mapping[str, Any], name: str) -> dict | None:
    for status in pod.get("status", {}).get("containerStatuses", []) or []:
        if status.get("name") == name:
            return dict(status)
    return None


def container_identity(pod: Mapping[str, Any], name: str) -> dict | None:
    """Return the running container's ID, image ID and start, or None while it does not run."""
    status = container(pod, name)
    running = (status or {}).get("state", {}).get("running")
    if status is None or not running or not status.get("containerID"):
        return None
    return {
        "container_id": status["containerID"].partition("://")[2] or status["containerID"],
        "image_id": status.get("imageID", ""),
        "started_at": running.get("startedAt", ""),
    }


def pod_ready(pod: Mapping[str, Any]) -> bool:
    conditions = pod.get("status", {}).get("conditions", []) or []
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)


def observed(workload: Mapping[str, Any] | None) -> str:
    """Return '' once the workload's controller has seen its current spec, else what it waits for.

    Until then its status, including its update revision, describes the previous spec.
    """
    if workload is None:
        return "it does not exist"
    generation = int(workload["metadata"].get("generation") or 0)
    seen = int((workload.get("status") or {}).get("observedGeneration") or 0)
    return "" if seen >= generation else f"its controller has not seen generation {generation}"


def statefulset_rolled(
    statefulset: Mapping[str, Any] | None, pods: Mapping[str, Mapping[str, Any] | None]
) -> str:
    """Return '' once a RollingUpdate StatefulSet has rolled out its current spec."""
    if why := observed(statefulset):
        return why
    assert statefulset is not None
    status = statefulset.get("status") or {}
    revision = status.get("updateRevision") or ""
    if not revision or status.get("currentRevision") != revision:
        return f"it is rolling its pods to revision {revision or 'unknown'}"
    for name, pod in pods.items():
        if pod is None:
            return f"pod {name} does not exist"
        if pod["metadata"].get("deletionTimestamp"):
            return f"pod {name} is terminating"
        held = (pod["metadata"].get("labels") or {}).get("controller-revision-hash")
        if held != revision:
            return f"pod {name} runs revision {held}, not {revision}"
        if not pod_ready(pod):
            return f"pod {name} is not Ready"
    return ""


def deployment_rolled(deployment: Mapping[str, Any] | None) -> str:
    """Return '' once a Deployment has rolled out its current spec."""
    if why := observed(deployment):
        return why
    assert deployment is not None
    status = deployment.get("status") or {}
    wanted = int(deployment.get("spec", {}).get("replicas", 1))
    updated = int(status.get("updatedReplicas") or 0)
    if updated < wanted:
        return f"{updated} of {wanted} pods run its current template"
    if (old := int(status.get("replicas") or 0) - updated) > 0:
        return f"{old} old pods are still running"
    if (available := int(status.get("availableReplicas") or 0)) < updated:
        return f"{available} of {updated} updated pods are available"
    return ""


def deployment_stuck(deployment: Mapping[str, Any] | None) -> str:
    """Return the message of a Deployment whose rollout passed its progress deadline, else ''."""
    for condition in (deployment or {}).get("status", {}).get("conditions", []) or []:
        if condition.get("type") == "Progressing" and condition.get("reason") == STUCK:
            return str(condition.get("message") or STUCK)
    return ""


def _instant(stamp: str) -> datetime | None:
    try:
        instant = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return instant if instant.tzinfo else instant.replace(tzinfo=UTC)


def lease_holder(lease: Mapping[str, Any] | None, routers: Mapping[str, Mapping[str, Any]]) -> str:
    """Return '' when the router Lease names a router process of `routers`, else why not."""
    if lease is None:
        return f"the Lease {kubernetes_objects.ROUTER_LEASE} does not exist"
    spec = lease.get("spec") or {}
    holder = str(spec.get("holderIdentity") or "")
    if not holder:
        return f"the Lease {kubernetes_objects.ROUTER_LEASE} names no holder"
    pod = holder_router(holder)
    if pod not in routers:
        return f"the Lease holder {holder} is no router pod"
    acquired = _instant(str(spec.get("acquireTime") or ""))
    started = _instant(str(routers[pod].get("started_at") or ""))
    if acquired is None or started is None or acquired < started:
        return f"the Lease holder {holder} took the Lease before pod {pod}'s router started"
    return ""


def stamp(job: dict[str, Any], inputs: Mapping[str, Any] | None) -> dict[str, Any]:
    """Annotate a gate Job with the digest of everything it runs."""
    content = (inputs or {}).get("binaryData") or {}, (inputs or {}).get("data") or {}
    digest = canonical_digest(
        {
            "labels": job["metadata"].get("labels") or {},
            "spec": job["spec"],
            "inputs": content,
        }
    )
    job["metadata"].setdefault("annotations", {})[SPEC_ANNOTATION] = digest
    return job
