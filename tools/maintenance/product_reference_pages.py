"""Hand-written parts of the stage, engine backend and command result reference pages."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Page:
    """Path, title, description and first paragraph of one reference page."""

    path: str
    title: str
    description: str
    intro: str


STAGES = Page(
    "reference/stages.md",
    "Deployment stages",
    "Every stage of the SSH, Kubernetes and local targets: scope, order, products, reuse, time "
    "limits and the changes that rerun each stage.",
    "Each deployment target has its own stage graph. Find the target in the table below. Its "
    "section lists every stage in run order with what the stage produces and what reruns it. For "
    "how the runner walks a graph, records facts and reuses an earlier run, see "
    "[Deployment stages and reuse](../concepts/deployment-stages.md).",
)

# Who runs the stages of each target, by the heading of its section.
TARGET_HEADER = ("Target", "Stages run by", "Section")
SSH_HEADING = "SSH hosts"
KUBERNETES_HEADING = "Kubernetes"
LOCAL_HEADING = "Local fleets"
SSH_RUNNER = "`narwhal deploy run --target ssh`"
KUBERNETES_RUNNER = "The fleet controller, for each NarwhalFleet"
LOCAL_RUNNER = "`narwhal deploy run --target local`"
LOCAL_DIRECT_TARGET = 'Local fleet whose template sets `"start": "direct"`'
LOCAL_LAUNCHED_TARGET = "Any other local fleet"

STAGE_COLUMNS = (
    "In each stage table, After lists the stages a stage runs after directly, and Produces lists "
    "the facts it records. The rerun table below each stage table shows what reruns a stage. A "
    "reusable stage copies its result from the `--reuse-from` or `spec.reuseFrom` run while "
    "every fact it depends on matches. In each rerun table, a change of the fact in the first "
    "column reruns the stages in the last column. An input comes from the fleet file, the "
    "secrets file or the command line, a product from a stage, and a live fact is a product that "
    "the runner checks again on every run."
)

SSH_TARGET = (
    "`narwhal deploy run --target ssh` runs every stage below, in this order. The instances of a "
    "concurrent stage run at once, up to `--concurrency`. `trial` runs only with `--trial`."
)

SSH_LIMITS = (
    "The default limit applies to each command a stage runs, on a host or on the workstation. A "
    "stage with no default limit runs no command under one. `spec.timeouts.stages.<stage>` sets "
    "the limit of one stage, and `spec.timeouts.defaultSeconds` the limit of every stage without "
    "its own."
)

KUBERNETES_TARGET = (
    "The fleet controller runs these stages for each NarwhalFleet. A stage has no time limit "
    "unless `spec.timeouts.stages.<stage>` or `spec.timeouts.defaultSeconds` sets one. The limit "
    "covers a whole stage attempt, with its Jobs and waits."
)

LOCAL_TARGET = (
    "`narwhal deploy run --target local` runs one of two graphs. A template that sets "
    '`"start": "direct"` starts its engines from a binary on the workstation. Every other '
    "template launches its engines through the engine launcher of its backend."
)

LOCAL_LAUNCHED = "Engines that the launcher starts"
LOCAL_DIRECT = "Engines that start directly"

BACKENDS = Page(
    "reference/backends.md",
    "Engine backends",
    "Connectors, role changes, launchers, cache capture, transfer measurement, tested media "
    "types and tested images of each engine backend.",
    "Narwhal ships {count} engine backends: {names}. Compare what each supports in "
    "[Capabilities](#capabilities) before you choose one. For how each connector moves the KV "
    "cache, see [KV handoff](../concepts/kv-handoff.md).",
)

BACKEND_CHOICES = (
    "A fleet sets two things in the router fleet file: `engine.backend` sets the backend, and "
    "`engine.connector` its KV connector, which defaults to the backend's default connector. The "
    "role model is not a setting. It follows from the backend and the connector, as the Role "
    "change column of [Connectors](#connectors) shows."
)

REQUEST_LIMITS = (
    "The router returns HTTP 400 for these chat requests:\n\n"
    "| Backend | Request |\n"
    "| --- | --- |\n"
    "| `trtllm` | `tool_choice` names a function |\n"
    "| `vllm` | `include_reasoning` is `false` |"
)

MEDIA_TYPES_INTRO = (
    "In chat `messages`, the router accepts only media types tested on the backend. "
    "For any other media type, it returns HTTP 400 before any engine receives the request."
)

MEDIA_LABELS = {"image": "Images", "video": "Video", "audio": "Audio", "embedding": "Embeddings"}

MEDIA_PARTS = (
    "The router determines a content part's media types from its `type` field and from any "
    "non-null media fields, regardless of `type`:"
)

MEDIA_TYPES = (
    "No backend is tested with embeddings. The `prompt_embeds` field of a content part in "
    "`messages` is an embedding. The top-level `prompt_embeds` field of `POST /v1/completions` "
    "is not a content part, and the router accepts it on every backend.\n\n"
    "A content part's `type` must be one of {text_parts}, or match a tested media "
    "type. The router also returns HTTP 400 for a content part with a `uuid`, because the "
    "engine would read media that it cached for another request. For the largest media that a "
    "request can carry, see [Request body](http-api/completions.md#request-body)."
)

# Capabilities that no launcher interface class describes.
CAPABILITIES = {
    "cache events": (
        "Cache events",
        "Publishes KV cache events, from which the attestation sidecar builds the prefix "
        "residency index that placement reads.",
    ),
    "launcher": (
        "Engine launcher",
        "Plans, checks and attests engine launches on SSH hosts, on Kubernetes and in a local "
        "fleet that launches its engines.",
    ),
    "direct": (
        "Direct start",
        'Starts the engine binary on the workstation, for a local template with `"start": '
        '"direct"`.',
    ),
    "media domains": (
        "Media domains",
        "Supports `serving.media_domains`, the hosts that engines may download media from.",
    ),
}

BACKEND_CAPABILITIES = (
    "`cache-capture` and `transfer-measure` run only for a backend with that capability. "
    "`narwhal deploy` runs a backend without an engine launcher only in a local fleet that starts "
    "its engines directly. The Helm chart can also start such a backend through "
    "[`directEngines`](configuration/helm-values.md#direct-engines)."
)

CONNECTORS = (
    "A sequential connector runs the decode leg after the prefill leg, and a concurrent one runs "
    "both legs at once. A staged connector claims a seat on each engine for its phase."
)

ROLE_MODELS = (
    "With engine-held roles on idle engines only, the role controller changes an engine only "
    "when it serves no request."
)

BACKEND_RELEASE = (
    "The release manifest lists the tested image of each backend. On Kubernetes it is the "
    "default of `spec.engines.image`. `deploy init` writes each launch default into "
    "`spec.engines.launch`. For first-token calibration, the maximum input length is the model "
    "context length minus the reserved output tokens and the backend's **Context shortfall**. "
    "If `spec.profiling.decodeRepeats` is unset, `profile` uses the **Decode repeats** value "
    "for the backend. A blank cell uses the `narwhal-profile` default of 3. "
    "When **Needs an engine key** is `Yes`, SSH deployments require `engineKey` in the secrets "
    "file, which `deploy init` creates for you. On Kubernetes, the controller creates a Secret "
    "if you omit `spec.engines.apiKeySecret`."
)

COMMAND_RESULTS = Page(
    "reference/files/command-results.md",
    "Command results and contract versions",
    "The narwhal.command-result document of --format json, its statuses and exit codes, the "
    "narwhal fleet action log, and the schema versions this build writes and reads.",
    "A command run with `--format json` prints one `narwhal.command-result` document on stdout "
    "and all other output on stderr. The sections below list its fields, the status and exit "
    "code of each outcome, the action log of `narwhal fleet` and the schema version of every "
    "registered contract. The calibration, profiling limits and fabric files have their own "
    "versions: see [Profile and calibration files](profiles.md) and [Attestation and fabric "
    "evidence](evidence.md). For the commands that accept `--format`, see the "
    "[CLI reference](../index.md).",
)

# Arguments of the narwhal-check run whose result the page shows, with a fleet file that is absent.
EXAMPLE_COMMAND = "narwhal-check"
EXAMPLE_ARGUMENTS = ("--format", "json", "--fleet", "no-such-fleet.json")

EXAMPLE_INTRO = (
    "This command specifies a fleet file that does not exist. It prints the document below on one "
    "line, shown here indented, and exits with status {exit_code}:"
)

EXAMPLE_NOTES = (
    "`status` is the outcome and `exit_code` the corresponding process exit code, as in "
    "[Statuses](#statuses). `schema_version` is the version of the `command_result` contract in "
    "[Contract versions](#contract-versions). Check both before you read `data`, which each "
    "operation defines for itself."
)

# Every key of a command result, in the order of the code that builds it.
RESULT_FIELDS = {
    "schema": "`narwhal.command-result`.",
    "schema_version": "Schema version of the document.",
    "command": "Installed command that ran, such as `narwhal` or `narwhal-check`.",
    "operation": "Operation of the command, such as `fleet drain`.",
    "status": "Outcome of the command. See [Statuses](#statuses).",
    "exit_code": "Process exit code that corresponds to the status.",
    "data": "Fields that the operation reports. Each command sets its own.",
    "artifacts": "Files that the command registered, one object each.",
    "artifacts[].kind": "Artifact type, assigned by the command.",
    "artifacts[].path": "Absolute path of the file.",
    "artifacts[].state": (
        "`created`, `updated` or `existing` from the file's size and modification time before "
        "and after the command, or `missing`."
    ),
    "errors": "Errors of the command, one object each. Empty on success.",
    "errors[].code": "Error code.",
    "errors[].message": "Error message.",
    "errors[].command": "Installed command that recorded the error.",
    "errors[].stage": "Stage or step that failed, when known.",
    "errors[].engine": "ID of the affected engine, when known.",
    "errors[].field": "Option or field that failed validation, when known.",
    "errors[].context": "Additional error context, when the command records it.",
}

RESULT_RULES = (
    "Keys are sorted. The document redacts known secrets and credential patterns in `data`, in "
    "error messages and contexts, and in artifact paths. It keeps schema names, and hex digests "
    "in fields whose names end in `sha256`, `digest` or `fingerprint`."
)

# Status meanings by status name.
STATUSES = {
    "success": "The operation completed.",
    "failed_gate": "A check or gate failed.",
    "invalid_input": "An argument, file or value was invalid or missing.",
    "degraded": "The operation completed, but a required condition is not met, such as a fleet "
    "that still differs from its fleet file.",
    "error": "The operation failed.",
    "interrupted": "An interrupt stopped the command.",
}

STATUS_RULES = (
    "The status of a command that sets none derives from its exit code: 0 is `success`, 1 "
    "`failed_gate`, 2 `invalid_input` and any other code `error`. A non-zero exit with no "
    "recorded error adds an error whose code is the status."
)

ERROR_CODES = """\
A command records its own error codes. An exception that ends a command records one of these:

| Cause | Status | Error code |
| --- | --- | --- |
| Argument parsing failed | `invalid_input` | `invalid_arguments` |
| Interrupt during a stage | `interrupted` | `stage_cancelled` |
| Interrupt outside a stage | `interrupted` | `interrupted` |
| Time limit reached | `error` | `stage_timeout` |
| Input file missing | `invalid_input` | `input_missing` |
| Output file already exists | `invalid_input` | `output_exists` |
| Permission denied | `error` | `permission_denied` |
| Invalid value | `invalid_input` | `invalid_input` |
| HTTP request failed | `error` | `engine_http_error` |
| Other OS, attribute, runtime or subprocess error | `error` | `operation_failed` |"""

ACTION_LOG = (
    "Each `narwhal fleet` action other than `status` and `watch` appends one line to "
    "`fleet/actions.jsonl` of the run directory. Without `--run`, it uses the default run "
    "directory if that exists. The line is the document "
    "that the command reports in `data`: the action document of the router or the fleet "
    "controller, with `target`, `run`, `at` and `finished_at` added, and `nonce` and `namespace` "
    "on Kubernetes. The file has mode 0600 in a directory that the user owns. For the action "
    "fields, see [Control routes](../http-api/control.md)."
)

CONTRACT_RULES = (
    "Each document carries `schema` and `schema_version`. A reader rejects a document whose "
    "`schema` differs, that has no `schema_version`, or whose version is not in the Reads column. "
    "A JSONL file carries them in each row or in the row's `meta` object. `narwhal-check "
    "--print-contract-versions` prints this table as a `narwhal.contract-manifest` document."
)

# Title and link of the page that documents each contract, relative to reference/files/.
CONTRACT_HOMES = {
    "fleet": ("Router fleet file", "../configuration/router-fleet-file.md"),
    "effective_config": ("Router fleet file", "../configuration/router-fleet-file.md"),
    "profiles": ("Profile and calibration files", "profiles.md"),
    "handoff": ("Router state files", "router-state.md"),
    "lease": ("Router state files", "router-state.md"),
    "lease_fence": ("Router state files", "router-state.md"),
    "residency_state": ("Router state files", "router-state.md"),
    "witness": ("Router state files", "router-state.md"),
    "lifecycle": ("Router state files", "router-state.md"),
    "membership": ("Router state files", "router-state.md"),
    "engine_builds": ("Router state files", "router-state.md"),
    "journal": ("Request journal", "journal.md"),
    "state": ("State route", "../http-api/state.md"),
    "metrics": ("Traffic metrics", "../telemetry/traffic-metrics.md"),
    "attestation": ("Attestation and fabric evidence", "evidence.md"),
    "cli": ("Contract versions", "#contract-versions"),
    "command_result": ("Result document", "#result-document"),
    "diagnostic_bundle": ("Diagnostic bundle", "diagnostic-bundle.md"),
    "deployment_run": ("Run record and deployment status", "run-record.md"),
    "deployment_status": ("Run record and deployment status", "run-record.md"),
    "trial": ("Capacity trial files", "capacity-trial.md"),
    "release_manifest": ("Release manifest", "release-manifest.md"),
}
