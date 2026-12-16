"""Lint, render and validate the Helm chart for each release `make chart-check` covers.

`python tools/maintenance/chart_check.py --chart <chart> --schemas <directory> --out <directory>`
writes the values of each release in `RELEASES` to `<out>/<release>.json`. For each one it runs
`helm lint --strict`, renders the chart to `<out>/<release>.manifests.yaml`, and validates the
manifests with kubeconform against the Kubernetes API schemas of one pinned commit and the CRD
schemas that `operator_schemas.py` and `gateway_crds.py` write. It exits 1 at the first command
that fails, and when a rendered container reads the control token or the engine key into its
environment.
"""

from __future__ import annotations

import argparse
import copy
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import yaml

from narwhal.backends import names as backend_names
from narwhal.deployment.launch_engine.backend import launcher
from narwhal.deployment.launch_engine.plan import API_KEY_ENV
from narwhal.deployment.provision import direct_engine_set
from narwhal.deployment.spec.fleet_resource.identity import GENERATED_SECRETS
from narwhal.deployment.spec.role_env import ATTESTATION_KEY_ENV, ENGINE_KEY_COPY
from narwhal.runtime.control_token import ROUTER_TOKEN_ENV
from tools.maintenance.fake_cluster import FABRIC_IMAGE

NAMESPACE = "example"
RELEASE = "narwhal"
NARWHAL_IMAGE = "registry.example/narwhal@sha256:" + "a" * 64
PROMETHEUS_IMAGE = "registry.example/prometheus@sha256:" + "e" * 64
GRAFANA_IMAGE = "registry.example/grafana@sha256:" + "f" * 64
LLAMACPP_IMAGE = "registry.example/llama.cpp@sha256:" + "d" * 64
# kubeconform's `default` location reads the master branch of yannh/kubernetes-json-schema.
KUBERNETES_SCHEMAS = (
    "https://raw.githubusercontent.com/yannh/kubernetes-json-schema/"
    "e62c03bd5a52fd34ff6ac28d083e2a300e0ae7c1/"
    "{{.NormalizedKubernetesVersion}}-standalone{{.StrictSuffix}}/{{.ResourceKind}}{{.KindSuffix}}.json"
)
GATEWAY = {"name": "inference", "namespace": "gateway"}
GATEWAY_PEERS = [
    {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "gateway"}},
        "podSelector": {"matchLabels": {"gateway.networking.k8s.io/gateway-name": "inference"}},
    }
]


def defaults() -> dict:
    """Return the release stamps alone, as the released chart installs."""
    return {"images": {"narwhal": NARWHAL_IMAGE, "host": FABRIC_IMAGE}}


def values() -> dict:
    """Return values with the state claim and the chart's own Prometheus and Grafana set."""
    return {
        "images": {"narwhal": NARWHAL_IMAGE},
        "state": {"claimName": "narwhal-state", "storageClassName": "shared", "size": "10Gi"},
        "monitoring": {
            "enabled": True,
            "prometheus": {
                "image": PROMETHEUS_IMAGE,
                "storage": {"storageClassName": "local", "size": "20Gi"},
                "resources": {"requests": {"cpu": "500m", "memory": "2Gi"}},
            },
            "grafana": {
                "image": GRAFANA_IMAGE,
                "admin": {
                    "secretName": "grafana-admin",
                    "userKey": "user",
                    "passwordKey": "password",
                },
            },
        },
    }


def direct_engines() -> dict:
    """Return `values()` with two direct engines."""
    document = values()
    document["directEngines"] = direct_engine_set.direct_values(
        backend="llamacpp",
        runtime={"backend": "llamacpp", "context_tokens": 2048, "slots": 2, "extra_args": []},
        binary="/app/llama-server",
        model_file="model.gguf",
        served_name="example-model",
        count=2,
        image=LLAMACPP_IMAGE,
        resources={
            "requests": {"cpu": "2", "memory": "2Gi"},
            "limits": {"cpu": "2", "memory": "2Gi"},
        },
        model_volume={"persistentVolumeClaim": {"claimName": "models", "readOnly": True}},
        shared={"storageClassName": "shared", "size": "1Gi"},
        namespace=NAMESPACE,
    )
    return document


def cluster_monitoring() -> dict:
    """Return `values()` with monitors and the dashboard set for the cluster's own stack."""
    document = values()
    document["monitoring"] = {
        "enabled": True,
        "serviceMonitors": {"enabled": True, "labels": {"release": "kube-prometheus-stack"}},
        "dashboardConfigMap": {"enabled": True},
    }
    return document


def gpu_metrics() -> dict:
    """Return `values()` with the GPUs of the engines scraped from the DCGM exporter pods."""
    document = values()
    document["monitoring"]["gpuMetrics"] = {"enabled": True}
    return document


def cluster_gpu_metrics() -> dict:
    """Return `cluster_monitoring()` with a PodMonitor for the DCGM exporter pods."""
    document = cluster_monitoring()
    document["monitoring"]["gpuMetrics"] = {"enabled": True}
    return document


def http_route() -> dict:
    """Return `values()` behind a Gateway through an HTTPRoute."""
    document = values()
    document["gateway"] = {"mode": "httpRoute", "parentRefs": [dict(GATEWAY)]}
    return document


def inference_pool() -> dict:
    """Return `cluster_monitoring()` behind a Gateway through an InferencePool."""
    document = cluster_monitoring()
    document["gateway"] = {
        "mode": "inferencePool",
        "parentRefs": [dict(GATEWAY)],
        "peers": copy.deepcopy(GATEWAY_PEERS),
    }
    return document


RELEASES: dict[str, Callable[[], dict]] = {
    "defaults": defaults,
    "values": values,
    "direct-values": direct_engines,
    "cluster-values": cluster_monitoring,
    "gpu-values": gpu_metrics,
    "cluster-gpu-values": cluster_gpu_metrics,
    "route-values": http_route,
    "pool-values": inference_pool,
}


CREDENTIAL_VARIABLES = frozenset(
    {
        ROUTER_TOKEN_ENV,
        API_KEY_ENV,
        ENGINE_KEY_COPY,
        ATTESTATION_KEY_ENV,
        *(launcher(name).api_key_env for name in backend_names() if name != "llamacpp"),
    }
)


def _containers(document: object) -> list[dict]:
    """Containers of every pod spec in a rendered document."""
    found: list[dict] = []
    if isinstance(document, dict):
        for key, value in document.items():
            if key in ("containers", "initContainers") and isinstance(value, list):
                found += [item for item in value if isinstance(item, dict)]
            else:
                found += _containers(value)
    elif isinstance(document, list):
        for value in document:
            found += _containers(value)
    return found


def fleet_secrets(documents: list[object]) -> set[str]:
    """Names of the Secrets that hold a fleet credential: generated or named by a fleet."""
    names = {secret["name"] for secret in GENERATED_SECRETS}
    for document in documents:
        if isinstance(document, dict) and document.get("kind") == "NarwhalFleet":
            spec = document.get("spec") or {}
            for named in (
                (spec.get("engines") or {}).get("apiKeySecret"),
                spec.get("controlTokenSecret"),
            ):
                if isinstance(named, dict) and named.get("name"):
                    names.add(named["name"])
    return names


def credential_variables(manifests: str) -> list[str]:
    """Container variables and Secret sources of rendered manifests with a fleet credential."""
    documents = list(yaml.safe_load_all(manifests))
    secrets = fleet_secrets(documents)
    found: list[str] = []
    for document in documents:
        for container in _containers(document):
            found.extend(
                f"{container.get('name')}: envFrom {source['secretRef']['name']}"
                for source in container.get("envFrom") or []
                if (source.get("secretRef") or {}).get("name") in secrets
            )
            for item in container.get("env") or []:
                reference = (item.get("valueFrom") or {}).get("secretKeyRef") or {}
                if item.get("name") in CREDENTIAL_VARIABLES or reference.get("name") in secrets:
                    found.append(f"{container.get('name')}: {item.get('name')}")
    return found


def run(command: list[str]) -> str:
    """Return the output of `command`, or exit 1 with what it printed."""
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        sys.stderr.write(result.stdout + result.stderr)
        raise SystemExit(1)
    return result.stdout


def check(
    chart: Path, schemas: Path, out: Path, helm: str, kubeconform: str, kube_version: str
) -> None:
    """Lint, render and validate `chart` for each release, writing each one's files in `out`."""
    out.mkdir(parents=True, exist_ok=True)
    for name, build in RELEASES.items():
        release = out / f"{name}.json"
        release.write_text(json.dumps(build(), indent=2) + "\n")
        chosen = ["--namespace", NAMESPACE, "-f", str(release)]
        run([helm, "lint", "--strict", str(chart), *chosen])
        manifests = out / f"{name}.manifests.yaml"
        manifests.write_text(
            run([helm, "template", RELEASE, str(chart), "--kube-version", kube_version, *chosen])
        )
        if held := credential_variables(manifests.read_text()):
            sys.stderr.write(
                f"{name}: these containers read a fleet credential into their environment, "
                f"which the container runtime records: {', '.join(held)}\n"
            )
            raise SystemExit(1)
        run(
            [
                kubeconform,
                "-strict",
                "-kubernetes-version",
                kube_version,
                "-schema-location",
                KUBERNETES_SCHEMAS,
                "-schema-location",
                f"{schemas}/{{{{.Group}}}}/{{{{.ResourceKind}}}}_{{{{.ResourceAPIVersion}}}}.json",
                str(manifests),
            ]
        )
        print(f"{name}: linted, rendered and validated")


def main() -> None:
    """Parse the command line and check the chart."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chart", type=Path, required=True, help="the chart directory")
    parser.add_argument("--schemas", type=Path, required=True, help="directory of the CRD schemas")
    parser.add_argument("--out", type=Path, required=True, help="directory for values and output")
    parser.add_argument("--helm", default="helm", help="the helm binary")
    parser.add_argument("--kubeconform", default="kubeconform", help="the kubeconform binary")
    parser.add_argument("--kube-version", required=True, help="Kubernetes version to render for")
    args = parser.parse_args()
    check(args.chart, args.schemas, args.out, args.helm, args.kubeconform, args.kube_version)


if __name__ == "__main__":
    main()
