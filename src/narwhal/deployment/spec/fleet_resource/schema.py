"""OpenAPI schema and printer columns of the NarwhalFleet."""

from __future__ import annotations

from .. import router_settings
from .engines import ENGINES
from .identity import (
    CONDITIONS,
    EXPORT_REQUEST,
    FLEET_REQUEST,
    KIND,
    MAX_RETAINED_RUNS,
    NAME,
    READY,
    ROUTER_TOKEN_SECRET,
    SHARED_SECRET,
    STAGES,
)
from .patterns import DNS_SUBDOMAIN, SHA256, TIME, UID
from .rules import (
    array_field,
    boolean_field,
    cel_rule,
    decimal_field,
    integer_field,
    object_field,
    string_field,
)
from .serving import (
    CALIBRATION,
    FABRIC,
    HAPROXY,
    IMAGES,
    PROFILING,
    RELEASE,
    ROUTERS,
    SLO,
    TIMEOUTS,
)
from .targets import SSH

KUBERNETES_REQUIRED = (
    ("has(self.engines.modelVolume)", "spec.engines.modelVolume is required on Kubernetes"),
    (
        "!has(self.engines.image) || !self.engines.image.startsWith('sha256:')",
        "a cluster pulls spec.engines.image, so name it by registry digest, not image ID",
    ),
    (
        "!has(self.images.haproxy) || !self.images.haproxy.startsWith('sha256:')",
        "a cluster pulls spec.images.haproxy, so name it by registry digest, not image ID",
    ),
)


KUBERNETES_REQUIRED_FIELDS = ("spec.engines.modelVolume",)


SSH_REQUIRED_FIELDS = ("spec.engines.image", "spec.engines.model.treeSha256")


TARGET_ONLY = {
    "spec.ssh": "SSH",
    "spec.engines.modelVolume": "Kubernetes",
    "spec.engines.resources": "Kubernetes",
    "spec.engines.nodeCount": "Kubernetes",
    "spec.engines.nodeSelector": "Kubernetes",
    "spec.engines.tolerations": "Kubernetes",
    "spec.engines.apiKeySecret": "Kubernetes",
    "spec.engines.model.fetch.tokenSecret": "Kubernetes",
    "spec.images.host": "Kubernetes",
    "spec.routers": "Kubernetes",
    "spec.controlTokenSecret": "Kubernetes",
    "spec.haproxy": "Kubernetes",
    "spec.until": "Kubernetes",
    "spec.stopped": "Kubernetes",
    "spec.retainRuns": "Kubernetes",
    "spec.reuseFrom": "Kubernetes",
}


_SPEC = object_field(
    "The deployment inputs of the fleet",
    {
        "release": RELEASE,
        "images": IMAGES,
        "engines": ENGINES,
        "slo": {**SLO, "default": {}},
        "firstTokenMarginS": decimal_field(
            "Seconds the first-token deadline adds to the calibrated candidate", default="0.1"
        ),
        "controller": router_settings.schema(
            "controller",
            "The role controller of the routers. An omitted field keeps the router's default",
        ),
        "serving": router_settings.schema(
            "serving",
            "Admission, the queue, retries and request limits of the routers. An omitted field "
            "keeps the router's default",
        ),
        "recovery": router_settings.schema(
            "recovery",
            "How the routers take a failing engine out of placement and back. An omitted field "
            "keeps the router's default",
        ),
        "profiling": PROFILING,
        "profiles": router_settings.schema(
            "profiles",
            "The fit errors that the profile stage accepts. An omitted field keeps the router's "
            "default",
        ),
        "calibration": CALIBRATION,
        "fabric": FABRIC,
        "routers": ROUTERS,
        "controlTokenSecret": object_field(
            "The Secret with the routers' control token, which the routes that change "
            "membership, trust, or lifecycle require: at least 32 random bytes, as 64 hex digits "
            "or 43 base64url characters. Name a new Secret to rotate the token. If omitted, "
            f"the controller creates the Secret `{ROUTER_TOKEN_SECRET['name']}` (owned by the "
            f"NarwhalFleet) and stores the token under `{ROUTER_TOKEN_SECRET['key']}`",
            {
                "name": string_field("The Secret's name", 253, pattern=DNS_SUBDOMAIN),
                "key": string_field("The key in the Secret", 253, pattern=r"^[-._A-Za-z0-9]+$"),
            },
            required=["name", "key"],
        ),
        "haproxy": HAPROXY,
        "timeouts": TIMEOUTS,
        "ssh": SSH,
        "until": string_field("The last stage to run; every stage by default", 63, enum=STAGES),
        "stopped": boolean_field(
            "Stop the routers, HAProxy, engines and Jobs, keeping the volumes", default=False
        ),
        "retainRuns": integer_field(
            "Run directories kept, the current one included", 1, MAX_RETAINED_RUNS, default=3
        ),
        "reuseFrom": string_field(
            "The fleet UID of an earlier run directory of the namespace, from "
            "status.previousRuns, whose profiles and calibration a pass copies while every input "
            "they depend on matches. Pruning keeps that directory",
            36,
            pattern=UID,
        ),
    },
    required=["engines"],
    rules=[
        *(cel_rule(rule, message) for rule, message in KUBERNETES_REQUIRED),
        cel_rule(
            "!has(self.engines.apiKeySecret) || !has(self.controlTokenSecret) || "
            "self.engines.apiKeySecret.name != self.controlTokenSecret.name || "
            "self.engines.apiKeySecret.key != self.controlTokenSecret.key",
            SHARED_SECRET,
        ),
    ],
)


_CONDITION = object_field(
    "One condition of the fleet",
    {
        "type": string_field(
            "The condition's type",
            316,
            pattern=r"^([a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*/)?"
            r"(([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9])$",
        ),
        "status": string_field("True, False or Unknown", 7, enum=["True", "False", "Unknown"]),
        "observedGeneration": {
            "type": "integer",
            "format": "int64",
            "minimum": 0,
            "description": "The generation the condition was set from",
        },
        "lastTransitionTime": string_field(
            "When the status last changed", TIME, format="date-time"
        ),
        "reason": string_field(
            "A CamelCase reason",
            1024,
            min_length=1,
            pattern=r"^[A-Za-z]([A-Za-z0-9_,:]*[A-Za-z0-9_])?$",
        ),
        "message": string_field("Meaning of the reason for this fleet", 32768),
    },
    required=["type", "status", "lastTransitionTime", "reason", "message"],
)


_STAGE_STATUS = object_field(
    "One stage's instances",
    {
        "passed": integer_field("Instances that passed", 0, 1_000_000),
        "total": integer_field("Instances the stage runs", 0, 1_000_000),
        "lastPassedTime": string_field("When an instance last passed", TIME, format="date-time"),
    },
)


_STATUS = object_field(
    "State the controller observed. Per-instance detail stays in the run record.",
    {
        "observedGeneration": {
            "type": "integer",
            "format": "int64",
            "minimum": 0,
            "description": "The generation the latest pass started from",
        },
        "conditions": array_field(
            "Ready, Reconciling, Stalled, Stopped, EngineNodesReady, and one per stage",
            _CONDITION,
            len(CONDITIONS) + len(STAGES),
            map_keys=["type"],
        ),
        "serving": boolean_field("The routers serve through HAProxy"),
        "stage": string_field(
            "The stage the latest pass runs or stopped at, or `stopped` once spec.stopped took "
            "effect",
            63,
        ),
        "engines": string_field(
            "Engines checked, of those in the fleet", 16, pattern=r"^[0-9]+/[0-9]+$"
        ),
        "stages": object_field(
            "Each stage's instances",
            dict.fromkeys(STAGES, _STAGE_STATUS),
        ),
        "model": object_field(
            "The checkpoint discover pinned",
            {
                "treeSha256": string_field(
                    "The tree the first discover that passed found on every engine node, for a "
                    "fleet that sets no spec.engines.model.treeSha256. Every later discover of "
                    "this fleet refuses another tree",
                    64,
                    pattern=SHA256,
                )
            },
        ),
        "previousRuns": array_field(
            "The fleet UIDs of the run directories an earlier fleet of this name left",
            string_field("A fleet UID", 36, pattern=UID),
            MAX_RETAINED_RUNS,
        ),
        "exports": array_field(
            f"The export Jobs the controller made for the latest {EXPORT_REQUEST} values",
            object_field(
                "One export request's answer: its Job and, once the Job's pod succeeds, the "
                "pod and the SHA-256 and size of the log the controller read from it; or why "
                "the export failed",
                {
                    "nonce": string_field("The request's nonce", 32, pattern=r"^[0-9a-f]{32}$"),
                    "job": string_field("The export Job's name", 63),
                    "uid": string_field("The export Job's UID", 36, pattern=UID),
                    "pod": string_field("The export Job's pod the controller read", 253),
                    "sha256": string_field(
                        "The SHA-256 of the pod's log", 64, pattern=r"^[0-9a-f]{64}$"
                    ),
                    "size": integer_field("The size of the pod's log in bytes", 0, 2**31 - 1),
                    "error": string_field("Reason the export failed", 1024),
                },
                required=["nonce"],
            ),
            4,
            map_keys=["nonce"],
        ),
        "fleetRequests": array_field(
            f"The controller's responses to the latest {FLEET_REQUEST} values",
            object_field(
                "One fleet request's answer: the router-check Job that runs it, then the "
                "outcome and the result document; or why the request failed",
                {
                    "nonce": string_field("The request's nonce", 32, pattern=r"^[0-9a-f]{32}$"),
                    "verb": string_field(
                        "The request's verb", 16, enum=["status", "drain", "readmit", "reset"]
                    ),
                    "job": string_field("The router-check Job's name", 63),
                    "outcome": string_field(
                        "The result's outcome", 16, enum=["ok", "degraded", "refused", "failed"]
                    ),
                    "result": string_field("The result document, as JSON", 32 * 1024),
                    "error": string_field("Reason the request failed", 1024),
                },
                required=["nonce"],
            ),
            4,
            map_keys=["nonce"],
        ),
    },
)


SCHEMA = object_field(
    "A Narwhal fleet: the engines, routers and gate Jobs of one namespace, and the inputs of "
    "its stage graph",
    {
        "apiVersion": string_field("The resource's API version", 64),
        "kind": string_field("The resource's kind", 64),
        "metadata": {"type": "object"},
        "spec": _SPEC,
        "status": _STATUS,
    },
    required=["spec"],
    rules=[
        cel_rule(
            f"self.metadata.name == '{NAME}'",
            f"a namespace holds one {KIND}, and it is named {NAME}",
        )
    ],
)


PRINTER_COLUMNS = [
    {"name": "Serving", "type": "boolean", "jsonPath": ".status.serving"},
    {
        "name": "Ready",
        "type": "string",
        "jsonPath": f'.status.conditions[?(@.type=="{READY}")].status',
    },
    {"name": "Stage", "type": "string", "jsonPath": ".status.stage"},
    {"name": "Engines", "type": "string", "jsonPath": ".status.engines"},
    {"name": "Age", "type": "date", "jsonPath": ".metadata.creationTimestamp"},
]
