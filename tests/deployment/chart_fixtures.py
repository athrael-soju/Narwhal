"""Synthetic engine launches and the chart values that `make chart-check` renders the chart with.

`python -m tests.deployment.chart_fixtures <values.json> <direct-values.json> <cluster-values.json>
<route-values.json> <pool-values.json> <defaults.json>` writes these values, in order:

- A release for a fleet of attested engines with every optional value set.
- A release of engines that start directly.
- The first release with its monitoring left to the cluster's Prometheus Operator and Grafana.
- The first release behind a Gateway's HTTPRoute.
- The third release, registered as an InferencePool.
- The release stamps alone, as the released chart installs with no values file.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import sys
from pathlib import Path

from narwhal.backends import load as load_backend
from narwhal.deployment import direct_engine_set
from narwhal.deployment.launch_engine import engine_set
from narwhal.deployment.launch_engine.backend import cache_capture
from narwhal.deployment.launch_engine.plan import prepare
from narwhal.deployment.launch_engine.runtime import digest
from tests.backends.contract import MODEL_CONFIG, fixtures, launch_record
from tests.deployment import kubernetes_cluster
from tests.deployment.fixtures import launcher_inputs
from tests.deployment.pod_fixtures import INPUTS, RDMA_TRANSFER, kubernetes_env

NAMESPACE = "example"
NARWHAL_IMAGE = INPUTS["NARWHAL_KUBERNETES_SIDECAR_IMAGE"]
HAPROXY_IMAGE = "registry.example/haproxy@sha256:" + "b" * 64
FABRIC_IMAGE = "registry.example/perftest@sha256:" + "c" * 64
PROMETHEUS_IMAGE = "registry.example/prometheus@sha256:" + "e" * 64
GRAFANA_IMAGE = "registry.example/grafana@sha256:" + "f" * 64
LLAMACPP_IMAGE = "registry.example/llama.cpp@sha256:" + "d" * 64
# The runtime section of a llama.cpp template, as `narwhal dev` reads it.
LLAMACPP_RUNTIME = {"backend": "llamacpp", "context_tokens": 2048, "slots": 2, "extra_args": []}
# Each engine role after the first listens 100 ports higher, as engines on one node must.
PORT_STEP = 100


def prepare_role(root: Path, number: int, backend: str = "vllm", **environment: str) -> Path:
    """Prepare the Kubernetes launch of engine role `number` in a directory of its own."""
    root.mkdir(parents=True)
    launcher = load_backend(backend).launcher()
    _, env = launcher_inputs(root)
    config = root / "model" / "config.json"
    config.write_text(json.dumps(MODEL_CONFIG))
    env["NARWHAL_MODEL_CONFIG_SHA256"] = digest(config)
    capture = cache_capture(launcher)
    if capture is not None:
        env["NARWHAL_CACHE_CAPTURE_HOOK"] = str(capture.cache_hook)
        env["NARWHAL_CACHE_CAPTURE_HOOK_SHA256"] = digest(capture.cache_hook)
    env = kubernetes_env(env)
    role = f"engine-{number}"
    offset = PORT_STEP * (number - 1)
    ports = {}
    for name in ("NARWHAL_ENGINE_PORT", "NARWHAL_ATTEST_PORT", "NARWHAL_KV_SIDE_CHANNEL_PORT"):
        ports[env[name]] = str(int(env[name]) + offset)
        env[name] = ports[env[name]]
    for name in [name for name in env if name.startswith("NARWHAL_NODE_1_")]:
        value = env.pop(name).replace("engine-1.", f"{role}.")
        for old, new in ports.items():
            value = value.replace(f":{old}", f":{new}")
        env[name.replace("_1_", f"_{number}_", 1)] = value
    env.update(environment)
    record = launch_record(copy.deepcopy(fixtures(backend).launch_runtime), None, RDMA_TRANSFER)
    record["role"] = role
    Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"]).write_text(json.dumps(record))
    run = root / "launch"
    with contextlib.redirect_stdout(io.StringIO()):
        prepare(run, env, backend="kubernetes")
    return run


# The engines' API credential, as the routers read it.
CREDENTIALS = {
    "engineApiKey": {
        "env": "NARWHAL_ENGINE_API_KEY",
        "secretName": "engine-credential",
        "key": "api-key",
    }
}


def example(root: Path, count: int = 2, backend: str = "vllm") -> tuple[list[Path], dict]:
    """Return the launches of `count` engines and what the controller builds their objects from.

    The second part holds their `engines` values, the Narwhal image their sidecars run and their API
    credential.
    """
    runs = [prepare_role(root / f"engine-{n}", n, backend) for n in range(1, count + 1)]
    document = {
        "images": {"narwhal": NARWHAL_IMAGE, "haproxy": HAPROXY_IMAGE, "host": FABRIC_IMAGE},
        "engines": engine_set.statefulset_values(runs),
        "credentials": CREDENTIALS,
    }
    return runs, document


def values(**overrides: object) -> dict:
    """Return chart values for the images, state claim, monitoring storage and Grafana login.

    They apply beside `fleet_fixtures.fleet()`.
    """
    document = {
        "images": {"narwhal": kubernetes_cluster.NARWHAL_IMAGE},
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
    document.update(overrides)
    return document


def direct_engines(count: int = 2, **overrides: object) -> dict:
    """Return the `directEngines` values of a llama.cpp fleet."""
    arguments: dict = {
        "backend": "llamacpp",
        "runtime": LLAMACPP_RUNTIME,
        "binary": "/app/llama-server",
        "model_file": "model.gguf",
        "served_name": "example-model",
        "count": count,
        "image": LLAMACPP_IMAGE,
        "resources": {
            "requests": {"cpu": "2", "memory": "2Gi"},
            "limits": {"cpu": "2", "memory": "2Gi"},
        },
        "model_volume": {"persistentVolumeClaim": {"claimName": "models", "readOnly": True}},
        "shared": {"storageClassName": "shared", "size": "1Gi"},
        "namespace": NAMESPACE,
    }
    arguments.update(overrides)
    return direct_engine_set.direct_values(**arguments)


def direct_example(count: int = 2) -> dict:
    """Complete chart values of direct engines, with no fleet resource."""
    return values(directEngines=direct_engines(count))


def cluster_monitoring(**overrides: object) -> dict:
    """Return `values()` with monitors, alert rules and dashboard set for the cluster's own stack.

    The chart then does not run Prometheus or Grafana.
    """
    document = values(**overrides)
    document["monitoring"] = {
        "enabled": True,
        "serviceMonitors": {"enabled": True, "labels": {"release": "kube-prometheus-stack"}},
        "dashboardConfigMap": {"enabled": True},
    }
    return document


# The Gateway the chart's HTTPRoute attaches to, and the NetworkPolicy peers of its pods.
GATEWAY = {"name": "inference", "namespace": "gateway"}
GATEWAY_PEERS = [
    {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "gateway"}},
        "podSelector": {"matchLabels": {"gateway.networking.k8s.io/gateway-name": "inference"}},
    }
]


def gateway(mode: str, base: dict | None = None, **settings: object) -> dict:
    """Return `base` (`values()` by default) behind the Gateway `GATEWAY` in `mode`."""
    document = copy.deepcopy(base) if base is not None else values()
    document["gateway"] = {"mode": mode, "parentRefs": [dict(GATEWAY)], **settings}
    if mode == "inferencePool":
        document["gateway"].setdefault("peers", copy.deepcopy(GATEWAY_PEERS))
    return document


def defaults() -> dict:
    """Return the release stamps alone: the chart's defaults with only the two images set.

    This is what `helm install` renders with no values file.
    """
    return {
        "images": {"narwhal": kubernetes_cluster.NARWHAL_IMAGE, "host": FABRIC_IMAGE},
    }


if __name__ == "__main__":
    Path(sys.argv[6]).write_text(json.dumps(defaults(), indent=2) + "\n")
    Path(sys.argv[1]).write_text(json.dumps(values(), indent=2) + "\n")
    Path(sys.argv[2]).write_text(json.dumps(direct_example(), indent=2) + "\n")
    Path(sys.argv[3]).write_text(json.dumps(cluster_monitoring(), indent=2) + "\n")
    Path(sys.argv[4]).write_text(json.dumps(gateway("httpRoute"), indent=2) + "\n")
    pool = gateway("inferencePool", cluster_monitoring())
    Path(sys.argv[5]).write_text(json.dumps(pool, indent=2) + "\n")
