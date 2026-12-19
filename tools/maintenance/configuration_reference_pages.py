"""Hand-written parts of the configuration reference pages."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from narwhal.deployment.spec.fleet_resource import patterns


@dataclass(frozen=True)
class Section:
    """One section of a page: a heading, the table that the generator builds, and text around it.

    `table` names the table as kind:argument; the generator's BUILDERS map each kind. `lead`
    keeps the paragraph that the table brings, the description of the object it documents.
    """

    heading: str = ""
    table: str = ""
    before: str = ""
    after: str = ""
    lead: bool = True
    level: int = 2


@dataclass(frozen=True)
class Page:
    """Title, description, first paragraph and sections of one reference page."""

    path: str
    title: str
    description: str
    intro: str
    sections: tuple[Section, ...]


@dataclass(frozen=True)
class Key:
    """Allowed values and meaning of a fleet file key that has no NarwhalFleet field.

    `default` replaces the default that the generator reads from the code.
    """

    values: str
    meaning: str
    default: str = ""


def _list(*items: str) -> str:
    return "\n".join(f"- {item}" for item in items)


FIXED_LENGTH = frozenset(
    {
        patterns.SHA256,
        patterns.UID,
        patterns.DIGEST,
        patterns.ENGINE_IMAGE,
        patterns.FABRIC_INTERFACE,
        r"^[0-9a-f]{32}$",
        r"^[0-9a-f]{40}$",
        r"^[0-9]{1,5}-[0-9]{1,5}$",
        r"^[0-9]+/[0-9]+$",
        r"^[a-z0-9][a-z0-9_.-]{0,62}$",
        r"^(|[a-z0-9][a-z0-9_.-]{0,62})$",
        r"^(([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9])?$",
        r"^(([A-Za-z0-9][-A-Za-z0-9_.]{0,61})?[A-Za-z0-9])?$",
        r"^[^\s@]+@sha256:[0-9a-f]{64}$",
        r"^(|[^\s@]+@sha256:[0-9a-f]{64})$",
        r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$",
    }
)

PATTERNS: dict[str, str] = {
    patterns.PRINTABLE: "Printable text",
    patterns.PATH: "Path",
    patterns.NORMALIZED: "Absolute path",
    patterns.DNS_SUBDOMAIN: "DNS subdomain name",
    patterns.HOST_NAME: "DNS label",
    patterns.SHA256: "64 lower-case hex digits",
    patterns.UID: "Kubernetes UID",
    patterns.DIGEST: "`<repository>@sha256:<hex>`",
    patterns.ENGINE_IMAGE: "`sha256:<hex>` or `<repository>@sha256:<hex>`",
    patterns.RESOURCE: "Extended resource name, `<domain>/<name>`",
    patterns.QUANTITY: "Kubernetes quantity, such as `200Gi`",
    patterns.CPU_QUANTITY: "Kubernetes CPU quantity, such as `500m`",
    patterns.FABRIC_INTERFACE: "Network interface name, 1 to 15 characters",
    patterns.DESTINATION: "SSH destination",
    patterns.ORIGIN: "`http://HOST:PORT`",
    patterns.TLS_ORIGIN: "`https://HOST:PORT`",
    patterns.BIND_ADDRESS: "`HOST:PORT`",
    r"^[-._A-Za-z0-9]+$": "Secret key name",
    r"^[0-9a-f]{32}$": "32 lower-case hex digits",
    r"^[0-9a-f]{40}$": "40 lower-case hex digits",
    r"^[0-9]{1,5}-[0-9]{1,5}$": "`LOW-HIGH` port range",
    r"^[0-9]+/[0-9]+$": "`CHECKED/TOTAL`",
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$": "`MAJOR.MINOR.PATCH`",
    r"^[^/\x00-\x1f\x7f-\x9f]+(/[^/\x00-\x1f\x7f-\x9f]+)*$": "Relative path",
    (
        r"^(hf://[A-Za-z0-9][A-Za-z0-9._/-]*|s3://[a-z0-9][a-z0-9.-]*[a-z0-9]"
        r"(/[^\x00-\x1f\x7f-\x9f]*)?|(host:|file://)?/[^\x00-\x1f\x7f-\x9f]+)$"
    ): "`hf://`, `s3://`, `host:` or absolute path",
    r"^https://[^\s/?#\x00-\x1f\x7f-\x9f]+(/[^\s?#\x00-\x1f\x7f-\x9f]*)?$": "`https://` URL",
    r"^[a-z0-9-]+$": "Lower-case letters, digits and hyphens",
    r"^[A-Za-z0-9.:\[\]-]+$": "Host name or address",
    (
        r"^([a-z0-9]([-a-z0-9.]*[a-z0-9])?/)?[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$"
    ): "Label key",
    r"^(([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9])?$": "Label value",
    r"^NARWHAL_[A-Z0-9_]+$": "`NARWHAL_` and upper-case letters, digits and underscores",
    r"^[0-9A-Fa-f:.]+$": "IP address",
    r"^http://[^\s/\x00-\x1f\x7f-\x9f]+/v1/attestation$": "`http://HOST:PORT/v1/attestation`",
    r"^[a-z0-9][a-z0-9_.-]{0,62}$": "Fleet name, 1 to 63 characters",
    (
        r"^([a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*/)?"
        r"(([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9])$"
    ): "Condition type",
    r"^[A-Za-z]([A-Za-z0-9_,:]*[A-Za-z0-9_])?$": "CamelCase reason",
    r"^[a-z0-9][a-z0-9_.-]*$": "Build name",
    r"^GPU-[0-9A-Za-z-]+$": "GPU UUID, `GPU-...`",
    r"^[^\s@]+@sha256:[0-9a-f]{64}$": "`<repository>@sha256:<hex>`",
    r"^(|[^\s@]+@sha256:[0-9a-f]{64})$": "Empty, or `<repository>@sha256:<hex>`",
    r"^[0-9]+(\.[0-9]+)?(k|[MGTPE]|[KMGTPE]i|m)?$": "Kubernetes quantity",
    (
        r"^([a-z0-9]([-a-z0-9.]*[a-z0-9])?/)?[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?$"
    ): "Resource name",
    r"^/[^\s]*$": "Absolute path",
    r"^[-._a-zA-Z0-9]+$": "Secret key name",
    (
        r"^([a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*/)?"
        r"[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$"
    ): "Label key",
    r"^(([A-Za-z0-9][-A-Za-z0-9_.]{0,61})?[A-Za-z0-9])?$": "Label value",
    r"^[a-z][a-z0-9_]*$": "Backend name",
    r"^[A-Za-z_][A-Za-z0-9_]*$": "Variable name",
    r"^(|[a-z0-9][a-z0-9_.-]{0,62})$": "Empty, or a fleet name of 1 to 63 characters",
    r"^(|https?://[^\s/@?#]+:[0-9]+(/[^\s?#]*)?)$": "Empty, or `http(s)://HOST:PORT[/PATH]`",
}

# Router settings, as the fleet file reader checks them.
SETTING_VALUES: dict[str, str] = {
    "slo.ttft_s": "Greater than 0",
    "slo.tpot_s": "Greater than 0",
    "slo.router_overhead_s": "0 or greater",
    "controller.min_prefill": "1 or greater",
    "controller.min_decode": "1 or greater",
    "controller.opening_prefill": "0 or greater",
    "controller.monitor_interval_s": "Greater than 0",
    "controller.monitor_failure_limit": "1 or greater",
    "controller.flip_history": "1 or greater",
    "controller.thresholds.expand": "Greater than 0",
    "controller.thresholds.shrink": "0 or greater, below `expand`",
    "controller.thresholds.cooldown_s": "0 or greater",
    "controller.thresholds.sustained_intervals": "1 or greater",
    "controller.thresholds.dwell_s": "0 or greater",
    "controller.thresholds.panic_ratio": "0 to turn it off, or 1 or greater",
    "controller.thresholds.flip_resident_guard": "0 or greater",
    "controller.reactive.window_s": "Greater than 0",
    "controller.reactive.evidence_span_s": "Greater than 0, at most `evidence_max_span_s`",
    "controller.reactive.evidence_max_span_s": "Greater than 0, at most `window_s`",
    "controller.reactive.evidence_min_arrivals": "1 or greater",
    "controller.reactive.demand_rise_tolerance": "0 or greater",
    "controller.reactive.confirmations": "1 or greater",
    "controller.reactive.utilization": "Greater than 0, at most 1",
    "controller.reactive.min_arrivals": "1 or greater",
    "controller.reactive.demand_floor": "Greater than 0",
    "controller.reactive.movement_margin": "0 or greater, below 1",
    "controller.reactive.step_s": "Greater than 0",
    "controller.reactive.decode_correction_min": "Greater than 0",
    "controller.reactive.decode_correction_max": "At least `decode_correction_min`",
    "controller.reactive.decode_correction_alpha": "Greater than 0, at most 1",
    "controller.reactive.decode_correction_min_samples": "1 or greater",
    "controller.reactive.prefill_correction_min": "Greater than 0",
    "controller.reactive.prefill_correction_max": "At least `prefill_correction_min`",
    "controller.reactive.prefill_correction_alpha": "Greater than 0, at most 1",
    "controller.reactive.prefill_correction_min_samples": "1 or greater",
    "serving.admission_margin": "0 or greater",
    "serving.max_connections": "1 or greater",
    "serving.queue_capacity": "0 or greater",
    "serving.queue_timeout_s": "0 or greater; greater than 0 with a queue",
    "serving.max_attempts": "1 to 3",
    "serving.retry_base_s": "Greater than 0",
    "serving.retry_cap_s": "At least `retry_base_s`",
    "serving.retry_budget": "0 or greater",
    "serving.retry_replenish": "0 to 1",
    "serving.max_request_bytes": "1 or greater",
    "serving.max_response_bytes": "1 or greater",
    "serving.max_journal_bytes": "1048576 (1 MiB) or greater",
    "serving.request_timeout_s": "Greater than 0",
    "serving.prefill_timeout_s": "Greater than 0, at most `request_timeout_s`",
    "serving.graceful_timeout_s": "Whole seconds, 0 or greater",
    "serving.media_domains": "Lowercase host names or IPv4 addresses, without a scheme or port",
    "serving.media_min_pixels": "0 or greater",
    "serving.media_max_pixels": "0, or at least `media_min_pixels`",
    "recovery.eject_after": "1 or greater",
    "recovery.readmit_every": "1 or greater",
    "recovery.liveness_every": "0 or greater",
    "recovery.liveness_misses": "1 or greater",
    "recovery.failure_quarantine_s": "0 or greater",
    "recovery.health.window_s": "1 or greater",
    "recovery.health.drift_band": "Greater than 1",
    "recovery.health.min_samples": "1 or greater",
    "recovery.health.probation_windows": "1 or greater",
    "recovery.health.evict_windows": "At least `probation_windows`",
    "profiles.max_decode_fit_mape": "Greater than 0, at most `controller.reactive.movement_margin`",
    "profiles.max_decode_cv_mape": "Greater than 0",
    "recovery.health.recovery_windows": "1 or greater",
    "recovery.health.probation_penalty_s": "0 or greater",
    "recovery.health.relative_band": "0 or greater",
}

SECTION_LINKS = {
    "slo": "[SLO and role control](role-control.md)",
    "controller": "[SLO and role control](role-control.md)",
    "serving": "[Serving](serving.md)",
    "recovery": "[Engine recovery](recovery.md)",
}

FILE_KEYS: dict[str, Key] = {
    "schema": Key("", "Document schema. Required."),
    "schema_version": Key("", "Version of the document schema. Required."),
    "model": Key("Text", "Model name that the engines serve. Required."),
    "engines": Key("List of objects", "The engines, one entry each. Required."),
    "slo": Key("Object", f"Latency targets: {SECTION_LINKS['slo']}. Required."),
    "controller": Key("Object", f"Role controller: {SECTION_LINKS['controller']}."),
    "serving": Key("Object", f"Admission, queue, retries and limits: {SECTION_LINKS['serving']}."),
    "engine": Key("Object", "Engine connectivity and authentication settings."),
    "recovery": Key("Object", f"Ejection and readmission: {SECTION_LINKS['recovery']}."),
    "profiles": Key("Object", "Profile store and permitted fit errors."),
    "engine_contract": Key(
        "Object", "Engine build and model layout that every engine must attest. Optional."
    ),
    "hardware": Key("Object", "Accelerator of each engine. Optional."),
    "engines[].iid": Key("Text, unique in the fleet", "Engine ID, such as `n1`. Required."),
    "engines[].url": Key(
        "`http://HOST:PORT`, or an endpoint that the environment resolves",
        "Base URL of the engine's OpenAI-compatible server. Required.",
    ),
    "engines[].role": Key("`prefill` or `decode`", "Initial role of the engine."),
    "engines[].pin": Key(
        "`true` or `false`",
        "Keep the engine in its initial role. A connector that fixes engine roles needs it on "
        "every engine.",
    ),
    "engines[].attestation_url": Key(
        "URL", "Attestation endpoint of the engine's sidecar. Empty when the engine has none."
    ),
    "engines[].shared_device": Key(
        "Object", "Share of one GPU the engine uses in a group of engines on that GPU."
    ),
    "engines[].shared_device.group": Key(
        "Text", "Name of the group of engines that share the GPU. Required."
    ),
    "engines[].shared_device.gpu_uuid": Key("GPU UUID", "UUID of the shared GPU. Required."),
    "engines[].shared_device.device_allowance": Key(
        "Greater than 0, at most 1", "Fraction of the GPU's memory that the group may take."
    ),
    "engines[].shared_device.gpu_memory_utilization": Key(
        "Greater than 0, at most 1", "Fraction of the GPU's memory that this engine takes."
    ),
    "slo.origin": Key(
        "`configured` or `derived`",
        "Where the targets come from: the operator, or `fleet-limits`, which derives them from "
        "the profiles and calibration.",
    ),
    "recovery.state_path": Key(
        "Path", "Handoff state file, written by the router and read by a standby or a resume."
    ),
    "engine.backend": Key("Name of an installed engine backend", "Engine backend of the fleet."),
    "engine.connector": Key(
        "Connector of the backend",
        "KV connector of the engines.",
        "The backend's default",
    ),
    "engine.dialect": Key(
        "The backend's dialect", "API dialect of the engines.", "The backend's dialect"
    ),
    "engine.tokenize": Key(
        "`true` or `false`",
        "Count prompt tokens through an engine's tokenize route. Off, the router estimates "
        "the count from `chars_per_token`, and the tokens of each image from its size. See "
        "[Path of one request](../../concepts/architecture.md#path-of-one-request).",
    ),
    "engine.chars_per_token": Key(
        "Greater than 0", "Characters per token of the estimate without tokenizing."
    ),
    "engine.tokenize_timeout_s": Key(
        "Greater than 0",
        "Seconds a tokenize request may take. A request with media that takes longer gets an "
        "estimated length instead of an error.",
    ),
    "engine.engine_api_key_env": Key(
        "Variable name",
        "Environment variable with the engines' API key. Empty when the engines require no key.",
    ),
    "engine.control_connections": Key(
        "0 or greater",
        "Connections for control requests, shared by every engine. 0 uses twice the engine "
        "count, at least 4.",
    ),
    "engine.pool_timeout_s": Key(
        "Greater than 0", "Seconds a request waits for a free connection to an engine."
    ),
    "engine.connect_timeout_s": Key(
        "Greater than 0", "Seconds a connection to an engine may take to open."
    ),
    "engine.health_timeout_s": Key(
        "Greater than 0", "Seconds a health or attestation request to an engine may take."
    ),
    "engine.decode_read_timeout_s": Key(
        "0 or greater", "Seconds between two reads of a decode stream. 0 waits without limit."
    ),
    "engine.first_token_timeout_s": Key(
        "Greater than 0, at most `serving.request_timeout_s`",
        "Base timeout in seconds for a decode leg's first token, excluding lent prefill, "
        "projected seat wait and queue extensions. Calibration requires a value above the "
        "measured candidate.",
    ),
    "engine.first_token_calibration_path": Key(
        "Path", "First-token calibration file. Empty for a fleet without calibration."
    ),
    "engine.attestation_key_path": Key(
        "Path",
        "File with the fleet's attestation key, which the router verifies each attestation's "
        "signature with. Required with `engine_contract`.",
    ),
    "profiles.path": Key("Path", "Profile store of the fleet."),
    "profiles.max_decode_fit_mape": Key(
        "Greater than 0, at most `controller.reactive.movement_margin`",
        "Maximum mean absolute percentage error permitted for a decode fit.",
    ),
    "profiles.max_decode_cv_mape": Key(
        "Greater than 0",
        "Maximum cross-validated mean absolute percentage error permitted for a decode fit.",
    ),
    "hardware.accelerator": Key("Text, not empty", "Accelerator product of each engine. Required."),
    "hardware.accelerators_per_engine": Key(
        "1 or greater", "Accelerators of each engine. Required."
    ),
    "hardware.tensor_parallel": Key(
        "1 to `accelerators_per_engine`", "Tensor-parallel size of each engine. Required."
    ),
    "engine_contract.engine_version": Key("Text", "Engine version. Required."),
    "engine_contract.image_digest": Key("`sha256:<hex>`", "Digest of the engine image."),
    "engine_contract.transfer_version": Key("Text", "Version of the KV transfer library."),
    "engine_contract.connector_version": Key("0 or greater", "Version of the KV connector."),
    "engine_contract.model_architecture": Key("Text", "Model architecture."),
    "engine_contract.model_dtype": Key("Text", "Model data type."),
    "engine_contract.kv_heads": Key("0 or greater", "KV heads of the model."),
    "engine_contract.head_size": Key("0 or greater", "Size of each attention head."),
    "engine_contract.hidden_layers": Key("0 or greater", "Hidden layers of the model."),
    "engine_contract.attention_backend": Key("Text", "Attention backend of the engine."),
    "engine_contract.kv_cache_dtype": Key("Text", "KV cache data type."),
    "engine_contract.cross_layers_blocks": Key(
        "`true`, `false` or `null`", "Whether the KV cache keeps blocks across layers."
    ),
    "engine_contract.hybrid_kv_cache_manager": Key(
        "`true`, `false` or `null`", "Whether the engine runs the hybrid KV cache manager."
    ),
    "engine_contract.connector": Key(
        "Text",
        "Contract name of the KV connector. Required.",
        "The contract name of `engine.connector`",
    ),
    "engine_contract.kv_role": Key("Text", "KV role of the connector."),
    "engine_contract.transfer_mode": Key("Text", "KV transfer mode."),
    "engine_contract.speculative_config": Key("Text", "Speculative decoding configuration."),
    "engine_contract.enforce_handshake_compat": Key(
        "`true`",
        "The connector's handshake compatibility check, which must stay on for a backend that "
        "attests it.",
        "`true` for a backend that attests it",
    ),
}

EFFECTIVE: dict[str, str] = {
    "schema": "`narwhal.effective-config`.",
    "schema_version": "Version of the document schema.",
    "scope": "`fleet_file`.",
    "source": "Absolute path of the fleet file.",
    "working_directory": "Directory the command ran in, against which relative paths resolve.",
    "settings": "The fleet file with every default filled in, in the form this page lists.",
    "derived.engine_count": "Number of engines.",
    "derived.control_connections": "`engine.control_connections`, or twice the engine count, "
    "at least 4, when it is 0.",
    "derived.data_keepalive_connections": "Idle data connections kept to each engine: half of "
    "`serving.max_connections`, at least 1.",
    "derived.control_keepalive_connections": "Idle control connections kept across every "
    "engine: half of `derived.control_connections`, at least 1.",
    "derived.max_concurrent": "Requests in flight at once: `serving.max_connections`.",
    "derived.http_retained_limit": "Requests in the router at once: `serving.max_connections` "
    "plus `serving.queue_capacity`.",
    "derived.uvicorn_graceful_timeout_s": "`serving.graceful_timeout_s` in whole seconds.",
    "artifact_paths.profiles": "Absolute path of the profile store.",
    "artifact_paths.state": "Absolute path of the handoff state file.",
    "artifact_paths.journal": "Absolute path of the request journal, beside the profile store.",
}

SECRETS: tuple[tuple[str, str, str], ...] = (
    (
        "routerToken",
        "At least 32 random bytes: 64 hex digits or 43 base64url characters",
        "Control token of the routers, which the routes that change membership, trust or "
        "lifecycle require. Required. It must differ from `engineKey`.",
    ),
    (
        "attestationKey",
        "At least 32 random bytes: 64 hex digits or 43 base64url characters",
        "Key that the attestation sidecars sign with and the routers verify with. Only the "
        "engine hosts and the router hosts receive it. It must differ from `routerToken` and "
        "`engineKey`. Without it, the key derives from `routerToken`, so every holder of the "
        "control token can sign an attestation.",
    ),
    (
        "engineKey",
        "At least 32 random bytes: 64 hex digits or 43 base64url characters",
        "API key for the engines. Required for SGLang and optional for other backends.",
    ),
    (
        "modelToken",
        "Text",
        "Access token of `spec.engines.model.fetch`: a Hub token, or "
        "`<access key ID>:<secret access key>[:<session token>]` for object storage.",
    ),
    (
        "sshPasswords",
        "Map of host name to password",
        "SSH password of each host, by its name in `spec.ssh.hosts`. A host without one "
        "authenticates with a key or the SSH agent.",
    ),
)

TEMPLATE_FIELDS: dict[str, str] = {
    "schema": "`narwhal.dev-template`.",
    "schema_version": "`1`.",
    "name": "Name of the template.",
    "start": "`direct` for a template that starts its engines directly from an engine server "
    "binary. Without it, `narwhal-engine` launches the engines.",
    "setup_default": "`true` on the template that `narwhal deploy init --target local` uses when "
    "none is given.",
    "model.repository": "Hugging Face repository of the model.",
    "model.revision": "Commit of the model repository.",
    "model.filename": "GGUF file of the model in the repository. A template without it serves "
    "a checkpoint directory.",
    "model.sha256": "SHA-256 of `model.filename`.",
    "model.mm_proj_filename": "Multimodal projector GGUF file in the repository. `narwhal deploy "
    "init --target local` downloads it beside `model.filename`, where the vLLM GGUF plugin looks "
    "for it.",
    "model.mm_proj_sha256": "SHA-256 of `model.mm_proj_filename`.",
    "model.files_sha256.<name>": "SHA-256 of each file of a checkpoint directory.",
    "model.served_name": "Model name that the router and the engines serve.",
    "model.quantization": "Quantization of the GGUF file.",
    "model.tokenizer_repository": "Hugging Face repository of the tokenizer files and "
    "`config.json`.",
    "model.tokenizer_revision": "Commit of the tokenizer repository.",
    "model.tokenizer_sha256.<name>": "SHA-256 of each tokenizer file.",
    "engine.url": "Download URL of an engine build archive, with `{name}` for the archive name.",
    "engine.binary": "File name of the engine server executable in the archive.",
    "engine.builds.<name>.detect": "Paths whose presence selects this build when "
    "`spec.local.accelerator` is `auto`.",
    "engine.builds.<name>.<name>": "Archives of the build for one machine architecture, each "
    "with its `name` and `sha256`.",
    "runtime.backend": "Engine backend.",
    "runtime.build": "llama.cpp build number that the engine binary must report.",
    "runtime.connector": "KV connector of the engines.",
    "runtime.context_tokens": "Context tokens of each request slot.",
    "runtime.slots": "Requests each engine serves at once. The context size of an engine is "
    "`context_tokens` times `slots`.",
    "runtime.memory_mib": "Memory each engine needs, in MiB, checked against the free memory "
    "before the engines start.",
    "runtime.extra_args": "More engine server arguments.",
    "runtime.expected_packages.<name>": "Required Python package versions for the engine runtime. "
    "Omit the local label (such as `2.13.0`) to match the same release with or without a local "
    "label (such as `2.13.0+cu130`). Include the local label to require an exact match.",
    "runtime.model_dtype": "Model data type.",
    "runtime.kv_cache_dtype": "KV cache data type.",
    "runtime.block_size": "KV cache block size in tokens.",
    "runtime.max_model_len": "Context length of each engine.",
    "runtime.max_num_seqs": "Requests each engine runs at once.",
    "runtime.decode_cuda_graph_memory_gb": "GPU memory in GB that a decode engine reserves "
    "for CUDA graphs.",
    "runtime.memory_reserve_mib": "GPU memory in MiB that each engine leaves free.",
    "runtime.ready_seconds": "Seconds an engine may take to become ready.",
    "runtime.environment.<name>": "Environment variables of each engine process.",
    "runtime.gguf_plugin_source_revision": "Commit of the vLLM GGUF plugin source.",
    "runtime.gguf_plugin_python_sha256": "SHA-256 of the GGUF plugin's Python sources, which "
    "the runtime check compares with the installed plugin.",
    "runtime.gguf_plugin_extension_sha256": "SHA-256 of the GGUF plugin's compiled extension.",
    "allocation.engine_count": "Number of engines, from 2 to 8.",
    "allocation.gpu_memory_utilization": "Fraction of the GPU's memory each engine uses.",
    "allocation.device_allowance": "Fraction of the GPU's memory that the engines on one GPU take.",
    "allocation.engine_memory_mib": "GPU memory of each engine in MiB, in place of the fractions.",
    "allocation.device_memory_mib": "GPU memory in MiB that the engines on one GPU take, in "
    "place of the fractions.",
    "gpu.product": "GPU product that the template requires.",
    "gpu.minimum_total_mib": "Smallest total GPU memory in MiB that the template accepts.",
    "gpu.reserve_mib": "GPU memory in MiB that must stay free beside the engines.",
    "ports.router": "TCP port of the router.",
    "ports.engine_first": "HTTP port of the first engine. Engine n uses this port plus n - 1.",
    "ports.attestation_first": "Attestation sidecar port of the first engine.",
    "ports.side_channel_first": "KV side-channel port of the first engine. Each SGLang "
    "engine takes the NCCL port 100 above its KV side-channel port.",
    "ports.ucx_range": "`LOW-HIGH` ports of the UCX TCP listeners.",
    "slo.<name>": "`slo` section of the fleet file the template writes.",
    "controller.<name>": "`controller` section of the fleet file the template writes.",
    "serving.<name>": "`serving` section of the fleet file the template writes.",
    "profile.<name>": "Option of the `narwhal-profile` run that profiles the engines: "
    "`profile.prefill_lens` is `--prefill-lens`. The `neighbour_` options apply only to "
    "engines that share a GPU.",
    "request.<name>": "Body fields that `narwhal dev ask` and `narwhal dev demo` add to each "
    "request.",
    "role_cycle.<name>": "Phases and expected role splits of the role-cycle measurement in "
    "the repository's measurement tools. No `narwhal` command reads it.",
}

CONDITION_MEANINGS: dict[str, str] = {
    "Ready": "Every stage up to `spec.until` passed in the latest pass, and the routers keep no "
    "engine out of placement.",
    "Reconciling": "A pass runs or retries, or a node with engines is not Ready.",
    "Stalled": "The controller waits for an edit of the fleet, and the message says what to "
    "change.",
    "Stopped": "`spec.stopped` took effect: the routers, HAProxy, engines and Jobs are deleted, "
    "and the volumes stay.",
    "EngineNodesReady": "Every node that runs an engine is Ready.",
    "<stage>": "Outcome of one stage of the latest pass: `True` once every instance passed, "
    "`Unknown` while one runs, `False` otherwise. The message lists why the stage ran and the "
    "failure.",
}

REASONS: tuple[tuple[str, str, str], ...] = (
    ("Ready", "Passed", "Every stage up to `status.stage` passed."),
    (
        "Ready",
        "EnginesHeld",
        "Every stage passed, and the routers keep engines out of placement. The message lists "
        "them.",
    ),
    ("Ready", "EngineNodeNotReady", "A node with engines is not Ready."),
    ("Ready", "EnginesStopped", "A stage failed and left the engines stopped."),
    ("Ready", "Stalled", "The pass stalled; `Stalled` has the reason."),
    ("Ready", "Running", "A pass runs the stage in the message."),
    ("Ready", "Retrying", "The pass retries; the message has the cause."),
    ("Ready", "Stopping", "The fleet stops."),
    ("Ready", "Stopped", "`spec.stopped` is true."),
    ("Reconciling", "Running", "A pass runs."),
    ("Reconciling", "Retrying", "The pass retries."),
    ("Reconciling", "Stopping", "The fleet stops."),
    (
        "Reconciling",
        "EngineNodeNotReady",
        "A node with engines is not Ready. A pass runs every 60 seconds until it returns.",
    ),
    ("Reconciling", "Ready", "Every stage passed."),
    ("Reconciling", "Stalled", "The fleet waits for an edit."),
    ("Reconciling", "Stopped", "The fleet is stopped."),
    ("Stalled", "NameRefused", "The fleet is not named `fleet`."),
    (
        "Stalled",
        "SchemaStale",
        "The installed custom resource definition (CRD) does not have the controller's "
        "schema. Apply the CRD of the release's chart with `kubectl apply --server-side`.",
    ),
    (
        "Stalled",
        "AdmissionPolicyMissing",
        "An admission policy of the chart, or its binding that denies, is missing.",
    ),
    ("Stalled", "InputRefused", "An input of the fleet is refused. The message lists each."),
    (
        "Stalled",
        "RouterStorageImmutable",
        "The edit changes `spec.routers` storage that the router StatefulSet cannot change.",
    ),
    (
        "Stalled",
        "SecretNotOwned",
        "A Secret the controller generates exists and the fleet does not own it, or it has no "
        "usable key.",
    ),
    ("Stalled", "StageFailed", "A stage failed. The message describes the failure."),
    ("Stalled", "Reconciling", "No stall: a pass runs."),
    ("Stalled", "Ready", "No stall: every stage passed."),
    ("Stalled", "Stopped", "No stall: the fleet is stopped."),
    ("Stopped", "Stopped", "The fleet is stopped."),
    ("Stopped", "Stopping", "`spec.stopped` is true and the fleet stops."),
    ("Stopped", "Running", "`spec.stopped` is false."),
    ("EngineNodesReady", "NodesReady", "Every engine node is Ready."),
    (
        "EngineNodesReady",
        "NodeNotReady",
        "A node is not Ready. The message lists its engines and how many stay on Ready nodes.",
    ),
    ("<stage>", "Passed", "Every instance passed."),
    (
        "<stage>",
        "Reused",
        "Every instance passed with evidence reused from an earlier run, which the message "
        "identifies.",
    ),
    ("<stage>", "Running", "An instance runs."),
    ("<stage>", "Failed", "An instance failed."),
    ("<stage>", "Timeout", "An instance ran past its timeout."),
    ("<stage>", "Interrupted", "An instance was interrupted."),
    ("<stage>", "Cancelled", "An instance was cancelled."),
    ("<stage>", "Invalidated", "A changed input invalidated an instance."),
)

# Template fields of the example on the local page, each with the fleet file field that replaces it.
TEMPLATE_EXAMPLE: tuple[tuple[str, str], ...] = (
    ("model.served_name", ""),
    ("allocation.engine_count", "`spec.local.engineCount`"),
    ("ports.router", "`spec.local.portBase`"),
    ("ports.engine_first", "`spec.local.portBase` plus 1"),
    ("slo.ttft_s", "`spec.slo.ttftS`"),
    ("slo.tpot_s", "`spec.slo.tpotS`"),
    ("serving.admission", "`spec.serving.admission`"),
)

# fleet_spec and dev.target require these sections on one target; the schema requires none of them.
SKELETON_REQUIRED: dict[str, str] = {
    "release": "required on SSH hosts",
    "ssh": "required",
    "local": "required",
}

# Fields of the example on the router fleet file page, with the values of
# config/fleet.example.yaml.
EXAMPLE_SPEC: dict[str, dict[str, Any]] = {
    "engines": {"model": {"name": "served-model"}},
    "slo": {"ttftS": "2.0", "tpotS": "0.1"},
    "serving": {"queueCapacity": 64, "queueTimeoutS": "2.0"},
}

KUBERNETES = "[Deploying to Kubernetes](../../deploy/kubernetes.md)"
SSH = "[Deploying to SSH hosts](../../deploy/ssh.md)"
FLEET_FILE = "[router fleet file](router-fleet-file.md)"
SPELLINGS = (
    "Each row lists a setting under both of its names: the NarwhalFleet field, below `spec`, "
    "and the {file} key that `narwhal deploy` writes from it. A row without a NarwhalFleet "
    "field exists only in the fleet file. A NarwhalFleet accepts decimals as strings, such as "
    '`"0.5"`, and the fleet file accepts JSON numbers. An omitted field keeps the router\'s '
    "default."
)

PAGES: tuple[Page, ...] = (
    Page(
        "reference/configuration/narwhalfleet.md",
        "NarwhalFleet",
        "Top-level fields of a NarwhalFleet, the page of each spec section, the cross-field "
        "rules, and the release, image, router, timeout and run control fields.",
        "A NarwhalFleet defines one fleet: its engines, its routers and the stages "
        "that deploy them. `narwhal deploy` reads it from a file for SSH hosts and the local "
        "target, and the Kubernetes controller reads it from the cluster. The tables below list "
        "the top-level fields, the page of each `spec` section and the sections too small for "
        f"a page of their own. For a deployment, see {KUBERNETES} or {SSH}.",
        (
            Section(
                "Resource",
                "skeleton:",
                before="A fleet has these fields. Each comment starts the sections of the "
                "targets it lists:",
                after="On SSH hosts, `narwhal deploy` refuses a fleet file that sets a "
                "Kubernetes-only field.\n\n"
                "A local fleet file has `local` in place of `engines`, and of the other "
                "sections only those in [Local target and dev "
                "templates](local.md#other-sections).",
            ),
            Section(table="resource:"),
            Section("Spec sections", "spec-map:reference/configuration/narwhalfleet.md"),
            Section(
                "Cross-field rules",
                "spec-rules:",
                before="The NarwhalFleet custom resource definition (CRD) enforces these rules, "
                "so the API server refuses a fleet that breaks one:",
            ),
            Section("`spec.release`", "spec:release"),
            Section("`spec.images`", "spec:images"),
            Section("`spec.routers`", "spec:routers"),
            Section("`spec.controlTokenSecret`", "spec:controlTokenSecret"),
            Section("`spec.haproxy`", "spec:haproxy"),
            Section(
                "`spec.timeouts`",
                "spec:timeouts",
                after="A stage takes its limit from `timeouts.stages`, then from "
                "`timeouts.defaultSeconds`, then from its built-in limit.",
            ),
            Section("Run control", "spec:until,stopped,retainRuns,reuseFrom"),
        ),
    ),
    Page(
        "reference/configuration/engines.md",
        "Engines and model",
        "Every field of spec.engines: the engine image, the model and its volume, devices, "
        "ports, placement, tolerations, the API key and launch inputs.",
        "`spec.engines` sets the engine image and the checkpoint the engines serve, and "
        "how discover places and connects them. For a deployment, see "
        f"{KUBERNETES} or {SSH}.",
        (
            Section("`spec.engines`"),
            Section(
                "Image and checkpoint",
                "spec:engines/image,model,modelVolume",
                before="What the engines run and serve, and on Kubernetes the volume with the "
                "checkpoint.",
                level=3,
            ),
            Section(
                "Placement and connection",
                "spec:engines/resources,fabricInterface,rdma,ports,nodes,gpusPerEngine,"
                "nodeCount,nodeSelector,tolerations,apiKeySecret",
                before="What discover reads to place the engines on nodes and GPUs, and the "
                "interface, ports and API key through which the engines and routers connect. "
                "Omit `engines.nodes` for discover to derive the engines.",
                level=3,
            ),
            Section(
                "Launch inputs",
                "spec:engines/launch",
                before="For the inputs that an entry may name and the launch document that "
                "discover writes from them, see [Engine launch settings](engine-launch.md).",
                level=3,
            ),
        ),
    ),
    Page(
        "reference/configuration/ssh.md",
        "SSH target",
        "Every field of spec.ssh and of the secrets file that it specifies.",
        "`spec.ssh` configures a fleet on SSH hosts: the hosts, SSH access from the "
        "workstation, the placement of the routers, the load balancer and the witness, and the "
        "monitoring stack. "
        f"For the task, see {SSH}.",
        (
            Section("`spec.ssh`", "spec-lead:ssh"),
            Section(
                "Hosts",
                "spec:ssh/hosts,modelDir,runDir,engines",
                before="The host inventory, the directories on each engine host and the "
                "settings of single engines.",
                level=3,
            ),
            Section(
                "Workstation access",
                "spec:ssh/knownHosts,jump,secretsFile,modelCache",
                before="How the workstation that runs `narwhal deploy` reaches the hosts, and "
                "the files it reads and keeps.",
                level=3,
            ),
            Section(
                "Secrets file",
                "secrets:",
                before="`spec.ssh.secretsFile` is the path of a YAML mapping of secrets. "
                "`narwhal deploy` refuses the file unless it is a regular file that the "
                "user owns and no other user can read or write, and refuses any key "
                "besides these:",
                after="A host in `sshPasswords` must be a name in `spec.ssh.hosts`.",
                level=3,
            ),
            Section(
                "Routers, load balancer, witness and monitoring",
                "spec:ssh/router,standby,loadBalancer,lease,monitoring",
                before="The hosts in `spec.ssh.hosts` that run the shared services of the fleet.",
                level=3,
            ),
        ),
    ),
    Page(
        "reference/configuration/local.md",
        "Local target and dev templates",
        "Every field of spec.local, the other sections of a local fleet file, every field of a "
        "narwhal.dev-template file and the installed templates.",
        "A local fleet file is a NarwhalFleet whose `spec.local` selects a dev template, which "
        "pins the model, the engine runtime, the memory budget and the ports. Each field of "
        "`spec.local` except `template` overrides the template. For the task, see [Running a "
        "local fleet](../../deploy/local.md).",
        (
            Section(
                "`spec.local`",
                "spec:local",
                after="Set `memory.engineMiB` and `memory.deviceMiB`, or "
                "`memory.engineFraction` and `memory.deviceFraction`.",
            ),
            Section(
                "What the template supplies",
                "template-example:",
                before="A fleet file selects a template and sets only what differs from it. "
                "`narwhal deploy init --target local` writes this `spec` for the default "
                "template, with `templateSha256` beside `template`. The table shows some "
                "of the values the template supplies and the fleet file field that "
                "replaces each. For every template field, see [Dev template "
                "fields](#dev-template-fields).",
            ),
            Section(
                "Other sections",
                "local-sections:",
                before="A local fleet file accepts these sections besides `spec.local`. `narwhal "
                "deploy` refuses every other section of `spec` with a message that points "
                "to its replacement, where one exists.",
            ),
            Section(
                "Dev template fields",
                "template-fields:",
                before="A dev template is a JSON document. A template whose `start` is `direct` "
                "downloads an engine build and starts the engines from its binary. Any other "
                "template launches its engines through `narwhal-engine` on the GPUs of the "
                "workstation. `<name>` stands for any key.",
            ),
            Section("Installed templates", "templates:"),
        ),
    ),
    Page(
        "reference/configuration/role-control.md",
        "SLO and role control",
        "Fields of spec.slo and spec.controller, with their router fleet file keys, "
        "defaults and allowed values.",
        "`spec.slo` sets the latency targets of a fleet and `spec.controller` the role "
        "controller of its routers. " + SPELLINGS.format(file=FLEET_FILE) + " For how the "
        "controller uses them, see [Role control](../../concepts/role-control.md).",
        (
            Section(
                "SLO",
                "settings:slo",
                before="TTFT is the time to first token of a request and TPOT its time per "
                "output token. Both targets are in seconds.",
                after="Set `spec.slo.ttftS` and `spec.slo.tpotS` together or not at all. "
                "Without them, on SSH hosts and Kubernetes, `fleet-limits` derives both from the "
                "profiles and calibration. A local fleet uses the targets of its template. "
                "The fleet file requires `slo.ttft_s` and `slo.tpot_s`.",
            ),
            Section(
                "Controller",
                "settings:controller",
                after="`min_prefill` plus `min_decode` must not exceed the number of engines, "
                "except in a fleet of one engine.\n\n"
                "A router that starts or takes over without a state handoff moves decode engines "
                "to prefill once, toward `opening_prefill` prefill engines and within the role "
                "minimums. At `0`, the router derives the count from the profiles and the TPOT "
                "target. See "
                "[Opening split](../../concepts/role-control.md#opening-split).",
            ),
            Section("Thresholds", "settings:controller.thresholds"),
            Section("Reactive control", "settings:controller.reactive"),
        ),
    ),
    Page(
        "reference/configuration/serving.md",
        "Serving",
        "Fields of spec.serving: admission, limits, queue, retries, timeouts, and media, with "
        "their router fleet file keys, defaults, and allowed values.",
        "`spec.serving` sets how the routers admit, queue, retry and bound requests. "
        + SPELLINGS.format(file=FLEET_FILE)
        + " For how admission and retries work, see "
        "[Admission and retries](../../concepts/admission.md).",
        (
            Section(
                "Admission",
                "settings:serving/admission,admission_margin,max_connections,prefill_on_decode",
                after="`prefill_on_decode` requires a connector whose engines serve either leg. "
                "Turning it on or off reruns the `profile` stage. With it on, the stage also "
                "measures how much prefill on a decode engine slows the engine's streams.",
            ),
            Section(
                "Queue",
                "settings:serving/queue_capacity,queue_timeout_s",
                after="A positive `queue_capacity` requires a positive `queue_timeout_s`.",
            ),
            Section(
                "Retries",
                "settings:serving/max_attempts,retry_base_s,retry_cap_s,retry_budget,"
                "retry_replenish",
            ),
            Section(
                "Size limits and timeouts",
                "settings:serving/max_request_bytes,max_response_bytes,max_journal_bytes,"
                "request_timeout_s,prefill_timeout_s,graceful_timeout_s",
                after="`engine.first_token_timeout_s` in the fleet file must not exceed "
                "`request_timeout_s`.",
            ),
            Section(
                "Media",
                "settings:serving/media_domains,media_min_pixels,media_max_pixels",
                after="`media_domains` requires vLLM. `narwhal deploy` passes the list to the "
                "engines, so a change restarts them. See "
                "[Media URLs](../../concepts/security.md#media-urls).\n\n"
                "Set `media_min_pixels` and `media_max_pixels` to `min_pixels` and "
                "`max_pixels`, or to `size.shortest_edge` and `size.longest_edge`, in the "
                "model's `preprocessor_config.json`. The router clamps each image's pixel count "
                "to that range when estimating tokens for image requests. See "
                "[Media prompt sizing](../../concepts/architecture.md#media-prompt-sizing).",
            ),
        ),
    ),
    Page(
        "reference/configuration/recovery.md",
        "Engine recovery",
        "Fields of spec.recovery and spec.recovery.health, with their router fleet file "
        "keys, defaults and allowed values.",
        "`spec.recovery` sets how the routers take a failing engine out of placement and back, "
        "and `spec.recovery.health` the latency drift checks. "
        + SPELLINGS.format(file=FLEET_FILE)
        + " For how the checks work, see [Engine health](../../concepts/engine-health.md).",
        (
            Section(
                "Recovery",
                "settings:recovery",
                before="These settings act on an engine that fails. Depending on their failure "
                "class, failed request legs eject the engine or start a verification. Missed "
                "liveness sweeps eject it, and readmission checks bring it back. See "
                "[Failure classes](../../concepts/engine-health.md#failure-classes), "
                "[Liveness sweep](../../concepts/engine-health.md#liveness-sweep) and "
                "[Readmission](../../concepts/engine-health.md#readmission).",
                after="`engine_restart_policy` `whole_wave` requires a complete "
                "`engine_contract` in the fleet file and a positive `liveness_every`.",
            ),
            Section(
                "Health",
                "settings:recovery.health",
                before="These settings act on an engine that serves every request and decodes "
                "slower than its profile. Probation raises its placement price, and the "
                "router ejects it at `evict_windows`. See [Decode "
                "drift](../../concepts/engine-health.md#decode-drift).",
                after="`min_samples` must not exceed the controller ticks in one window, "
                "`window_s` divided by `controller.monitor_interval_s`.",
            ),
        ),
    ),
    Page(
        "reference/configuration/measurement.md",
        "Profiling, calibration and fabric",
        "Every field of spec.profiling, spec.profiles, spec.calibration, spec.fabric and "
        "spec.firstTokenMarginS.",
        "These sections set the workloads of the `profile`, `calibrate` and fabric stages, and "
        "the margin of the first-token deadline. For the tasks, see "
        "[Profiling engines](../../measure/profiling.md), "
        "[Running preflight and calibration](../../measure/preflight.md) and "
        "[Qualifying the transfer fabric](../../deploy/fabric.md).",
        (
            Section(
                "`spec.profiling`",
                "spec:profiling",
                after="The lengths and concurrency levels are the points at which the "
                "`profile` stage measures each engine, so they set the range of load that the "
                "saved profile is fitted on.",
            ),
            Section(
                "`spec.profiles`",
                "settings:profiles",
                after="The `profile` stage rejects an engine's profile whose decode fit error "
                "exceeds either limit. Raising `maxDecodeFitMape` above "
                "`spec.controller.reactive.movementMargin` requires raising that margin too.",
            ),
            Section(
                "`spec.calibration`",
                "spec:calibration",
                after="The `calibrate` stage times the first token of one group of "
                "requests for each directed pair of engines and input length, and `samples` "
                "is the requests in each group. The calibration "
                "file's candidate deadline, `candidate_deadline_s`, is the largest candidate "
                "of the groups.",
            ),
            Section(
                "`spec.firstTokenMarginS`",
                "spec:firstTokenMarginS",
                before="The `fleet-limits` stage sets the first-token deadline of the "
                "routers, `engine.first_token_timeout_s` in the fleet file, to the "
                "calibration's candidate plus this margin.",
            ),
            Section(
                "`spec.fabric`",
                "spec:fabric",
                after="The workload sets the rate that each directed edge must carry, which "
                "the fabric stages compare with the rate they measure.",
            ),
        ),
    ),
    Page(
        "reference/configuration/status.md",
        "NarwhalFleet status",
        "Every status field, condition type, condition reason and printer column of a "
        "NarwhalFleet.",
        "The Kubernetes controller writes the status of a NarwhalFleet after each pass, and "
        "`kubectl get narwhalfleets` prints its printer columns. For how to read it during "
        "operation, see [Checking fleet state](../../operate/state.md).",
        (
            Section(
                "Printer columns",
                "columns:",
                before="`kubectl get narwhalfleets` prints one row for the fleet of the "
                "namespace. A serving fleet of two engines whose latest pass passed every "
                "stage reads as follows, with its age in place of `<age>`:",
                after="The `Ready` column shows only the status of the condition. The reason and "
                "message of each condition are in `status.conditions`, which `kubectl "
                "describe narwhalfleet fleet` prints. [Conditions](#conditions) lists the "
                "types and [Reasons](#reasons) the reasons of each.",
            ),
            Section("Fields", "status:"),
            Section("Conditions", "conditions:"),
            Section("Reasons", "reasons:"),
        ),
    ),
    Page(
        "reference/configuration/router-fleet-file.md",
        "Router fleet file",
        "The narwhal.fleet document that a router reads: its sections, the keys without a "
        "NarwhalFleet field and the effective configuration that narwhal config inspect "
        "prints.",
        "A router loads its configuration from a fleet file, a `narwhal.fleet` JSON document. "
        "`narwhal deploy` writes it from the NarwhalFleet; for a manually started router, the "
        "operator writes it. For that path, see [Running a router with existing "
        "engines](../../deploy/manual.md).",
        (
            Section(
                "From a NarwhalFleet",
                "fleet-example:",
                before="NarwhalFleet fields use camel case below `spec` and represent "
                "decimals as strings. Fleet file keys use snake case at the top level and "
                "JSON numbers. From the fields of the first block, `narwhal "
                "deploy` writes the keys of the second:",
                after="The `discover` stage writes [`engines`](#engines) and "
                "[`hardware`](#hardware) from the hosts that it inspects. Only the local "
                "target writes [`shared_device`](#enginesshared_device), for engines that "
                "share a GPU. A manually written fleet file sets them directly.",
            ),
            Section(
                "Sections",
                "file:",
                after="The reader rejects an unknown key at every level, so that a typo cannot "
                "fall back to a default. A key that starts with `_` is ignored.",
            ),
            Section("`engines`", "file:engines[]"),
            Section(
                "`engines[].shared_device`",
                "file:engines[].shared_device",
                after="A group has 2 to 8 engines with the same `gpu_uuid` and "
                "`device_allowance`, whose `gpu_memory_utilization` adds up to at most the "
                "allowance.",
            ),
            Section(
                "`engine`",
                "file:engine",
                after="The connector must be one of the backend's, and the dialect the "
                "backend's own. A connector that fixes engine roles needs `pin` on every engine.",
            ),
            Section("`profiles`", "file:profiles"),
            Section("`hardware`", "file:hardware"),
            Section(
                "`engine_contract`",
                "file:engine_contract",
                after="A field that the backend does not attest must stay unset.",
            ),
            Section(
                "Effective configuration",
                "effective:",
                before="`narwhal config inspect` prints the effective configuration of a fleet "
                "file, a `narwhal.effective-config` document:",
            ),
        ),
    ),
    Page(
        "reference/configuration/helm-values.md",
        "Helm chart values",
        "Every value of the narwhal chart, with its default, allowed values and the objects "
        "that it renders.",
        "The narwhal chart installs the NarwhalFleet custom resource definition (CRD), the "
        "controller and the objects that a fleet's namespace needs. Helm validates every value "
        "against `values.schema.json`. For the task, see [Helm chart "
        "installation](../../deploy/helm-chart.md).",
        (
            Section(
                "Objects",
                before="Every install renders the controller Deployment with its ServiceAccount, "
                "Roles, ClusterRoles, bindings and ConfigMap; the engine and router "
                "ServiceAccounts, Roles and bindings, a fleet editor Role and the router "
                "Lease; the admission policies of the namespace and of its Secrets, with "
                "their bindings; and the PersistentVolumeClaim of the [state "
                "volume](#state-volume). Each section below lists the objects its values "
                "add.",
            ),
            Section("Images", "helm:images,releaseManifest"),
            Section(
                "Controller",
                "helm:controller,sidecarUser",
                after="`sidecarUser` must differ from `controller.runAsUser` and from 10001.",
            ),
            Section(
                "State volume",
                "helm:state",
                before="These values set the PersistentVolumeClaim of the state volume, where "
                "the controller stores the run directory of each fleet, with its run record "
                "and the evidence of every stage attempt, and the work tree of each run. "
                "`spec.retainRuns` sets the number of run directories to retain. `helm "
                "uninstall` does not delete the claim. See "
                "[State volume](../../concepts/kubernetes-controller.md#state-volume).",
            ),
            Section(
                "HAProxy",
                "helm:haproxy",
                before="`haproxy.disruptionBudget.enabled` renders the PodDisruptionBudget of "
                "HAProxy.",
            ),
            Section(
                "Routers",
                "helm:routers",
                before="When `routers.disruptionBudget.enabled` is `true`, the chart creates a "
                "PodDisruptionBudget that limits voluntary evictions to one router pod at a time.",
            ),
            Section(
                "Model volumes and runtimes",
                "helm:modelVolumeSources,modelHostPathPrefixes,modelNfsServers,"
                "modelNfsPathPrefixes,modelCsiDrivers,runtimeClassNames",
            ),
            Section(
                "Network policy",
                "helm:networkPolicy",
                before="`networkPolicy.enabled` renders the NetworkPolicy of the routers.",
            ),
            Section(
                "Gateway",
                "helm:gateway",
                before="A non-empty `gateway.mode` renders an HTTPRoute. With `inferencePool`, "
                "it also renders the InferencePool and the endpoint picker's Deployment, Service, "
                "ServiceAccount, Role and NetworkPolicy.",
                after=_list(
                    "`gateway.mode` `httpRoute` or `inferencePool` requires at least one "
                    "`parentRefs` entry.",
                    "`inferencePool` with `networkPolicy.enabled` requires `gateway.peers`.",
                ),
            ),
            Section(
                "Monitoring",
                "helm:monitoring",
                before="`monitoring.enabled` renders the Prometheus and Grafana Deployments, "
                "Services and ConfigMaps, with a PersistentVolumeClaim for each `storage`. "
                "`monitoring.serviceMonitors.enabled` replaces Prometheus with a "
                "ServiceMonitor, PodMonitors, a ScrapeConfig and a PrometheusRule. "
                "`monitoring.dashboardConfigMap.enabled` replaces Grafana with a dashboard "
                "ConfigMap. With `monitoring.gpuMetrics.enabled`, the chart configures its "
                "Prometheus to scrape Data Center GPU Manager (DCGM) exporter pods. It also "
                "renders a Prometheus ServiceAccount plus a Role and RoleBinding in the "
                "exporter's namespace. When `serviceMonitors.enabled` is also true, the chart "
                "renders a PodMonitor for the exporter pods instead.",
                after=_list(
                    "`monitoring.enabled` requires `grafana`, and `prometheus.image` unless "
                    "`serviceMonitors.enabled`, and `grafana.image` unless "
                    "`dashboardConfigMap.enabled`.",
                    "`serviceMonitors.enabled` requires `dashboardConfigMap.enabled` and "
                    "refuses `alertmanagerUrl`.",
                    "`grafana.admin` requires `secretName`, `userKey` and `passwordKey` together.",
                ),
            ),
            Section(
                "Direct engines",
                "helm:directEngines",
                before="A non-empty `directEngines` renders the engines' StatefulSet, "
                "headless Service and shared PersistentVolumeClaim.",
                after="A non-empty `directEngines` requires every field below it.",
            ),
        ),
    ),
)
