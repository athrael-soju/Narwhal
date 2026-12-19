"""Schema of spec.ssh in a NarwhalFleet."""

from __future__ import annotations

from collections.abc import Sequence

from ....observability.stack.make_targets import DEFAULT_FLEET
from ....observability.stack.start.services import (
    DEFAULT_GRAFANA_BIND_ADDRESS,
    DEFAULT_PROMETHEUS_LISTEN_ADDRESS,
)
from ... import model_fetch
from .. import router_settings
from .identity import MAX_ENGINES
from .patterns import (
    BIND_ADDRESS,
    DESTINATION,
    FABRIC_INTERFACE,
    HOST_NAME,
    ORIGIN,
    PATH,
    PRINTABLE,
    SHA256,
    TLS_ORIGIN,
)
from .rules import (
    array_field,
    boolean_field,
    cel_rule,
    decimal_field,
    integer_field,
    object_field,
    string_field,
)
from .serving import PROFILING, SLO


def _path(description: str) -> dict:
    return string_field(description, 4096, min_length=1, pattern=PATH)


def _origin(description: str) -> dict:
    return string_field(description, 256, pattern=ORIGIN)


def _role_host(
    description: str,
    *,
    url: str,
    required: Sequence[str] = ("url",),
    more: dict | None = None,
) -> dict:
    return object_field(
        description,
        {
            "host": string_field("The name of the host in spec.ssh.hosts", 63, pattern=HOST_NAME),
            "url": _origin(url),
            **(more or {}),
        },
        required=required,
    )


_BALANCER_TLS = object_field(
    "A TLS listener of HAProxy, beside the HTTP one",
    {
        "url": string_field(
            "Clients use this URL to reach the TLS listener. The URL's hostname must match the "
            "certificate. HAProxy listens on the URL's host and port unless `bind` sets another "
            "address",
            256,
            pattern=TLS_ORIGIN,
        ),
        "bind": string_field(
            "HOST:PORT HAProxy binds with TLS, such as 0.0.0.0:8443, when it differs from the "
            "host and port of url. url then only names the certificate's host and the origin "
            "clients use",
            262,
            pattern=BIND_ADDRESS,
        ),
        "certificate": _path(
            "The PEM file on the load balancer's host with the certificate, its chain and the "
            "private key. The SSH user must be able to read it"
        ),
    },
    required=["url", "certificate"],
)


_SSH_ENGINE = object_field(
    "One engine's own settings on its host, by engine number",
    {
        "engine": integer_field(
            "The engine's number, from 1, as discover or engines.nodes numbers them", 1, 64
        ),
        "modelDir": _path(
            "The checkpoint directory on this engine's host. Model downloads require a "
            "subdirectory, such as /data/model"
        ),
        "runDir": _path("An existing directory on this engine's host"),
        "address": string_field(
            "The fabric address, when the interface has several global addresses",
            45,
            pattern=r"^[0-9A-Fa-f:.]+$",
        ),
        "url": _origin("The engine's URL, when it is reachable at another address or port"),
        "attestationUrl": string_field(
            "The attestation sidecar's URL, http://HOST:PORT/v1/attestation, when it is "
            "reachable at another address or port",
            256,
            pattern=r"^http://[^\s/\x00-\x1f\x7f-\x9f]+/v1/attestation$",
        ),
    },
    required=["engine"],
)


SSH = object_field(
    "SSH hosts only: the hosts, how the workstation connects to them, the router pair and "
    "the monitoring stack. The fleet controller ignores it. Relative paths resolve against the "
    "working directory of narwhal deploy",
    {
        "knownHosts": _path(
            "The known-hosts file that contains the verified key of every host and of the jump "
            "host. "
            "narwhal deploy checks each key against it and never writes to it"
        ),
        "jump": string_field(
            "Optional jump host for every connection, an alias or user@host. It "
            "authenticates with a key or the SSH agent",
            253,
            pattern=DESTINATION,
        ),
        "secretsFile": _path(
            "The file with the router control token, the engine API key and the SSH passwords. "
            "It must be a regular file the user owns, readable by nobody else, mode 0600 or 0400"
        ),
        "hosts": array_field(
            "The hosts. Engines, routers and the load balancer that name one host share it",
            object_field(
                "One host",
                {
                    "name": string_field(
                        "The host's name, which engines.nodes[].node and the router fields use",
                        63,
                        pattern=HOST_NAME,
                    ),
                    "destination": string_field(
                        "The SSH destination: an alias of your SSH config, user@host, or "
                        "ssh://user@host:port",
                        253,
                        pattern=DESTINATION,
                    ),
                    "engines": boolean_field(
                        "Whether discover places engines on the host. false for a host without "
                        "GPUs that runs only a router, HAProxy or the witness",
                        default=True,
                    ),
                },
                required=["name", "destination"],
            ),
            MAX_ENGINES + 3,
            min_items=1,
            map_keys=["name"],
        ),
        "router": _role_host(
            "The primary router. Its host is the host of engine-1 by default",
            url="http://HOST:PORT the router binds. With a standby, the standby and the load "
            "balancer reach it there, so HOST is not a loopback address",
        ),
        "standby": _role_host(
            "The standby router of a router pair, on another host than the primary's. Without "
            "it, the fleet runs one router with no failover",
            url="http://HOST:PORT the standby router binds",
            required=("host", "url"),
        ),
        "loadBalancer": _role_host(
            "The HAProxy load balancer of a router pair. Its host is the primary router's by "
            "default",
            url="http://HOST:PORT HAProxy binds, the origin clients use",
            more={"tls": _BALANCER_TLS},
        ),
        "lease": object_field(
            "How the router pair elects its primary: through narwhal-witness, which grants the "
            "lease",
            {
                "witnessHost": string_field(
                    "The host, from spec.ssh.hosts, that runs the witness on port 8470. It "
                    "defaults to the load balancer's host. Give a host other than both router "
                    "hosts, so the pair survives the loss of either",
                    63,
                    pattern=HOST_NAME,
                ),
            },
        ),
        "modelDir": _path(
            "The checkpoint directory on each engine host, which the engine mounts read-only. "
            "Required unless every engine sets its own in spec.ssh.engines. Model downloads "
            "require a subdirectory, such as /data/model"
        ),
        "runDir": _path(
            "An existing directory on each engine host. Required unless every engine sets its "
            "own in spec.ssh.engines"
        ),
        "modelCache": _path(
            "The workstation directory where the model stage caches the "
            "spec.engines.model.fetch checkpoint before it streams the tree to each engine "
            f"host. Defaults to "
            f"{model_fetch.DEFAULT_CACHE}"
        ),
        "engines": array_field("Per-engine settings", _SSH_ENGINE, 64, map_keys=["engine"]),
        "monitoring": object_field(
            "The monitoring stack on the primary router's host",
            {
                "fleetName": string_field(
                    "The fleet label of every series",
                    63,
                    pattern=r"^[a-z0-9][a-z0-9_.-]{0,62}$",
                    default=DEFAULT_FLEET,
                ),
                "alertmanagerUrl": string_field(
                    "The Alertmanager Prometheus sends alerts to, http(s)://HOST:PORT with an "
                    "optional path. Without one, alerts show only on the Prometheus alerts page",
                    512,
                    pattern=PRINTABLE,
                ),
                "grafanaBindAddress": string_field(
                    "The address Grafana listens on, without a port: Grafana always listens on "
                    f"port 3000. The default is {DEFAULT_GRAFANA_BIND_ADDRESS}",
                    64,
                    pattern=PRINTABLE,
                ),
                "prometheusListenAddress": string_field(
                    "The address and port Prometheus listens on, ADDRESS:PORT, which the capacity "
                    f"trial queries. The default is {DEFAULT_PROMETHEUS_LISTEN_ADDRESS}",
                    64,
                    pattern=PRINTABLE,
                ),
                "gpuExporterPort": integer_field(
                    "The port of the NVIDIA Data Center GPU Manager (DCGM) exporter that you run "
                    "on each engine host. When set, Prometheus scrapes each engine GPU from the "
                    "exporter on its host",
                    1,
                    65535,
                ),
                "targetsUrl": string_field(
                    "Origin written to NARWHAL_TARGETS_URL in the router role files, used only "
                    "when you run the monitoring stack outside narwhal deploy. During deployment, "
                    "Prometheus reads engine targets from the load balancer in a router pair, or "
                    "from the router in a single-router fleet",
                    256,
                    pattern=PRINTABLE,
                ),
            },
            default={},
        ),
    },
    required=["knownHosts", "secretsFile", "hosts", "router"],
    rules=[
        cel_rule(
            "!has(self.standby) || has(self.loadBalancer)",
            "a router pair needs spec.ssh.loadBalancer",
        )
    ],
)


LOCAL = object_field(
    "A fleet on one workstation, from a dev template that pins the model, the runtime, the "
    "memory budget and the ports. Each field but template overrides the template",
    {
        "template": string_field(
            "The dev template: an installed template's file name, such as "
            "direct-ernie45-03b-v1.json, or a template file's path, relative to the fleet file",
            1024,
            min_length=1,
            pattern=PATH,
        ),
        "templateSha256": string_field(
            "The template file's SHA-256, which init writes; plan and run refuse a template "
            "that differs",
            64,
            pattern=SHA256,
        ),
        "engineCount": integer_field("Engines; the template's own count by default", 2, 8),
        "portBase": integer_field(
            "The router's port. Engine HTTP ports start at +1, and for engines the template "
            "launches attestation ports at +101, KV side-channel ports at +201 and, for a "
            "backend that takes them, NCCL ports at +301",
            1,
            65535,
        ),
        "accelerator": string_field(
            "For a template that starts its engines directly, the engine build: auto selects by "
            "the host's devices, none keeps the model on the CPU, and another value selects a "
            "build the template pins. Default auto",
            32,
            pattern=r"^[a-z0-9][a-z0-9_.-]*$",
        ),
        "engineBinary": _path(
            "For a template that starts its engines directly, an engine server executable of "
            "the pinned build, in place of the one run downloads"
        ),
        "model": _path(
            "The model on the workstation, matching the template's checksums: a GGUF file, with "
            "any projector file the template pins beside it, or a checkpoint directory. Default: "
            "the Hugging Face cache's copy, or one run downloads"
        ),
        "tokenizerDir": _path(
            "For a template that launches its engines, the directory with the tokenizer files "
            "and config.json. Default: the Hugging Face cache's copy, or one run downloads"
        ),
        "gpus": array_field(
            "For a template that launches its engines, physical GPU UUIDs. One entry is the GPU "
            "every engine shares; with several, engine n runs on the nth. Default: the only GPU "
            "nvidia-smi lists",
            string_field("A GPU UUID", 128, pattern=r"^GPU-[0-9A-Za-z-]+$"),
            8,
            min_items=1,
        ),
        "interface": string_field(
            "For a template that launches its engines, the KV transfer interface. Default eth0",
            15,
            pattern=FABRIC_INTERFACE,
        ),
        "memory": object_field(
            "For a template that launches its engines, each engine's GPU memory and the memory "
            "the engines on one GPU may take: in MiB, or as fractions of the GPU's memory",
            {
                "engineMiB": integer_field("Each engine's GPU memory in MiB", 1, 2**31 - 1),
                "deviceMiB": integer_field(
                    "The GPU memory the engines on one GPU take", 1, 2**31 - 1
                ),
                "engineFraction": decimal_field("Each engine's fraction of the GPU's memory"),
                "deviceFraction": decimal_field("The fraction the engines on one GPU take"),
            },
        ),
    },
    required=["template"],
)


LOCAL_SPEC = object_field(
    "The inputs of a fleet on one workstation",
    {
        "local": LOCAL,
        "slo": {
            **SLO,
            "description": "The fleet's service-level objective, in seconds. Without ttftS and "
            "tpotS, the router uses the SLO targets of the template",
        },
        "controller": router_settings.schema("controller", "The router's role controller"),
        "serving": router_settings.schema("serving", "The router's admission and queue"),
        "recovery": router_settings.schema("recovery", "How the router ejects and readmits"),
        "profiling": PROFILING,
        "profiles": router_settings.schema("profiles", "The fit errors that profiling accepts"),
    },
    required=["local"],
)
