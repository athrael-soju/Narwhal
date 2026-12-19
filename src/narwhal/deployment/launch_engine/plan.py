"""Launch plan of an engine and the checks of its model files and environment."""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import re
import stat
import sys
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from narwhal.files import digest, regular_file_digest, write_private

from ...runtime.control_token import ROUTER_TOKEN_ENV
from ...serving.policy import check_media_domains
from .. import credential_files
from .backend import (
    EngineLauncher,
    ModelFormats,
    cache_capture,
    engine_backend,
    launcher,
    plan_launcher,
)
from .checkpoint import checkpoint_status, file_status, inspect_checkpoint, json_digest
from .runtime import KEYED, code_digest, keyed_digest, salt_file
from .settings import KV_SIDE_CHANNEL_PORT_ENV, NCCL_PORT_ENV, switch

BACKENDS = ("container", "kubernetes", "native")
API_KEY_ENV = "NARWHAL_ENGINE_KEY"
KV_EVENTS_ROOT = Path("/tmp")
MODEL_MOUNT = "/model"
HOOK_MOUNT = "/narwhal-hooks"
KV_EVENTS_MOUNT = "/narwhal-kv-events"
CREDENTIALS = "credentials"
POD_ADDRESS_ENV = "NARWHAL_POD_IP"
POD_ADDRESS = f"$({POD_ADDRESS_ENV})"
KV_EVENTS_SOCKETS = {"endpoint": "events.sock", "replay_endpoint": "replay.sock"}
# Linux holds a Unix socket path in 108 bytes, with its terminating NUL.
MAX_SOCKET_PATH_BYTES = 107
SECRET_WORDS = ("PASSWORD", "TOKEN", "SECRET", "API_KEY", "SSH")
MAX_DISCOVERED_CONTEXT = 16384
MODEL_DTYPES = ("bfloat16", "float16")
DEFAULT_MODEL_DTYPE = "bfloat16"
DEFAULT_KV_CACHE_DTYPE = "auto"
MODEL_DTYPE_ADVICE = "set the spec.engines.launch entry NARWHAL_MODEL_DTYPE to bfloat16 or float16"
HOOK_FILES = frozenset({"launch_engine.py", "launch.json", "sitecustomize.py"})


def validate_runtime(runtime: dict) -> None:
    """Reject a runtime record that its engine backend cannot launch."""
    launcher(runtime.get("backend")).validate_runtime(runtime)


def check_versions_and_dtype(runtime: dict, kv_cache_dtypes: tuple[str, ...]) -> None:
    """Reject unresolved package versions and dtypes outside those the backend launches."""
    packages = runtime.get("expected_packages", {})
    if any(not isinstance(v, str) or not v or "<" in v for v in packages.values()):
        raise ValueError("runtime.expected_packages requires resolved version strings")
    if runtime.get("model_dtype") not in MODEL_DTYPES:
        raise ValueError("runtime.model_dtype must be bfloat16 or float16")
    if runtime.get("kv_cache_dtype") not in kv_cache_dtypes:
        raise ValueError(
            f"runtime.kv_cache_dtype must be one of {', '.join(kv_cache_dtypes)}. Discovery "
            "writes it from the spec.engines.launch entry NARWHAL_KV_CACHE_DTYPE"
        )


def check_media_support(runtime: dict) -> None:
    """Reject media domains that are invalid or set for an unsupported backend."""
    domains = runtime.get("media_domains", [])
    check_media_domains("runtime.media_domains", domains)
    backend = engine_backend(runtime.get("backend"))
    if domains and not backend.media_domains:
        raise ValueError(
            f"runtime.media_domains must be empty: Narwhal does not support it for "
            f"{backend.label} engines"
        )


def check_extra_args(args: list[str], value_options: set[str], flag_options: set[str]) -> None:
    """Reject extra engine arguments outside the allowed options."""
    if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
        raise ValueError("runtime.extra_args must be an argument list")
    index = 0
    while index < len(args):
        flag = args[index]
        if flag in value_options and index + 1 < len(args) and not args[index + 1].startswith("--"):
            index += 2
        elif flag in flag_options:
            index += 1
        else:
            raise ValueError(f"unsupported or incomplete runtime option: {flag}")


def check_environment(
    environment: dict,
    managed: set[str],
    prefixes: tuple[str, ...],
    forbidden: tuple[str, ...] = SECRET_WORDS,
) -> None:
    """Reject runtime variables that are managed, secret or outside the allowed prefixes."""
    for name, value in environment.items():
        if (
            not re.fullmatch(r"[A-Z][A-Z0-9_]*", name)
            or name in managed
            or not (name.startswith(prefixes) or name in ("LD_LIBRARY_PATH", "PYTHONPATH"))
            or any(word in name for word in forbidden)
            or not isinstance(value, str)
            or any(c in value for c in "\r\n\0")
        ):
            raise ValueError(f"unsupported runtime environment field: {name}")


def option(args: list[str], name: str) -> str | None:
    """Value of an option that appears once in an argument list."""
    positions = [i for i, arg in enumerate(args) if arg == name]
    if len(positions) != 1 or positions[0] + 1 >= len(args):
        return None
    return args[positions[0] + 1]


def checkpoint_dtype(model: dict) -> object:
    """Dtype declared by a model configuration."""
    text_model = model.get("text_config", model)
    return text_model.get("dtype", text_model.get("torch_dtype", model.get("torch_dtype")))


def launch_dtype(found: object, setting: Callable[[str, str], str]) -> str:
    """Model dtype of a launch, from the launch setting or the checkpoint."""
    dtype = setting("MODEL_DTYPE", str(found or DEFAULT_MODEL_DTYPE))
    if dtype not in MODEL_DTYPES:
        raise ValueError(MODEL_DTYPE_ADVICE)
    return dtype


def unloadable_dtype(model: Mapping) -> str | None:
    """Checkpoint dtype outside the supported launch dtypes, when there is one."""
    found = checkpoint_dtype(dict(model))
    if not found or found in MODEL_DTYPES:
        return None
    return str(found)


def discovered_settings(
    observed: dict, setting: Callable[[str, str], str], default_args: list[str]
) -> tuple[str, int, list, dict, dict]:
    """Dtype, context length, engine arguments and environment resolved from discovery."""
    dtype = launch_dtype(observed.get("model_dtype"), setting)
    max_len = min(
        int(observed.get("max_model_len") or MAX_DISCOVERED_CONTEXT), MAX_DISCOVERED_CONTEXT
    )
    context_length = int(setting("CONTEXT_LENGTH", str(max_len)))
    args = json.loads(setting("ENGINE_ARGS", json.dumps(default_args)))
    if not isinstance(args, list):
        raise ValueError("ENGINE_ARGS must be a JSON array")
    environment = dict(observed["image_environment"])
    overrides = json.loads(setting("ENGINE_ENV", "{}"))
    if not isinstance(overrides, dict):
        raise ValueError("ENGINE_ENV must be a JSON object")
    environment.update(overrides)
    return dtype, context_length, args, environment, overrides


def discovered_launch_settings(setting: Callable[[str, str], str]) -> dict:
    """Prefix caching, cache events and tokenizer given in the launch settings."""
    fields: dict = {}
    for name in ("PREFIX_CACHING", "KV_EVENTS"):
        raw = setting(name, "")
        if raw:
            if raw not in ("true", "false"):
                raise ValueError(
                    f"set the spec.engines.launch entry NARWHAL_{name} to true or false"
                )
            fields[name.lower()] = raw == "true"
    tokenizer = setting("TOKENIZER", "")
    if tokenizer:
        fields["tokenizer"] = tokenizer
    return fields


def discovered_record(
    backend: str,
    connector: str,
    observed: dict,
    dtype: str,
    context_length: int,
    fields: dict,
    setting: Callable[[str, str], str],
) -> dict:
    """Runtime record assembled from discovered values."""
    record = {
        "backend": backend,
        "connector": connector,
        "expected_packages": observed["packages"],
        "model_dtype": dtype,
        "kv_cache_dtype": setting("KV_CACHE_DTYPE", DEFAULT_KV_CACHE_DTYPE),
        "context_length": context_length,
        **fields,
    }
    sequences = setting("MAX_SEQUENCES", "")
    if sequences:
        record["max_sequences"] = int(sequences)
    return record


def gpu_transport(role: str, transfer: Mapping, visibility: str, *, pod: bool = False) -> str:
    """UCX GPU transport of an engine, checked against its GPU runtime and transfer transport."""
    rocm = visibility == "ROCR_VISIBLE_DEVICES"
    allowed: tuple[str, ...]
    if transfer.get("transport") == "ucx_rdma" or pod:
        allowed = ("rocm_copy",) if rocm else ("cuda_copy",)
    else:
        allowed = ("rocm",) if rocm else ("cuda", "cuda_copy")
    value = transfer.get("gpu_tls", allowed[0])
    if value not in allowed:
        raise ValueError(
            f"{role}: transfer.gpu_tls is incompatible with the GPU runtime and transport; "
            f"use {' or '.join(allowed)}"
        )
    return value


def ipc_cache_off(ipc_cache: str | None) -> bool:
    """Whether the UCX CUDA IPC cache setting turns the cache off."""
    return ipc_cache is not None and (ipc_cache.lower() in ("n", "no") or ipc_cache == "0")


def publishes_kv_events(engine: EngineLauncher, runtime: dict) -> bool:
    """Whether the engine publishes cache events under a runtime record."""
    return switch(runtime, engine.launch_settings, "prefix_caching") and switch(
        runtime, engine.launch_settings, "kv_events"
    )


def side_channel_port(env: Mapping[str, str]) -> int:
    """KV side channel port in the deployment environment."""
    return int(env[KV_SIDE_CHANNEL_PORT_ENV])


def nccl_port(engine: EngineLauncher, runtime: dict, env: Mapping[str, str]) -> int | None:
    """NCCL port of an engine: the one its extra arguments set, else the planned one."""
    flag = engine.nccl_port_flag
    if flag is None:
        return None
    chosen = option(runtime.get("extra_args", []), flag) or env.get(NCCL_PORT_ENV)
    if not chosen:
        raise ValueError(f"set {NCCL_PORT_ENV}, or {flag} in runtime.extra_args")
    return int(chosen)


def kv_events_policy(
    engine: EngineLauncher, runtime: dict, socket_dir: Path, engine_dir: str
) -> dict | None:
    """Socket directory and endpoints of cache-event publication, None when it is off."""
    if not publishes_kv_events(engine, runtime):
        return None
    for name in KV_EVENTS_SOCKETS.values():
        if len(str(socket_dir / name).encode()) > MAX_SOCKET_PATH_BYTES:
            raise ValueError(
                f"cache-event socket path under {socket_dir} exceeds "
                f"{MAX_SOCKET_PATH_BYTES} bytes; the socket root or user ID is too long"
            )
    return {
        "socket_dir": str(socket_dir),
        **{key: f"ipc://{engine_dir}/{name}" for key, name in KV_EVENTS_SOCKETS.items()},
    }


def kv_events_directory(plan: dict) -> None:
    """Create the private socket directory of the cache events of a plan."""
    if plan.get("kv_events") is None or plan.get("backend") == "kubernetes":
        return
    directory = Path(plan["kv_events"]["socket_dir"])
    for path in (directory.parent, directory):
        with contextlib.suppress(FileExistsError):
            path.mkdir(mode=0o700)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError(f"{path} must be a directory private to the launching user")


def container_options(plan: dict) -> list[str]:
    """Docker options shared by every container of a plan."""
    kv_events_directory(plan)
    return list(plan["common"])


def remove_kv_events_directory(plan: dict) -> None:
    """Remove the cache-event sockets and their directory."""
    if plan.get("kv_events") is None:
        return
    directory = Path(plan["kv_events"]["socket_dir"])
    for name in KV_EVENTS_SOCKETS.values():
        (directory / name).unlink(missing_ok=True)
    with contextlib.suppress(FileNotFoundError):
        directory.rmdir()


def requires_remote_code(model_dir: Path, *, include_tokenizer: bool = True) -> bool:
    """Whether the model or tokenizer configuration names custom code."""

    def has_auto_map(value: object) -> bool:
        if isinstance(value, dict):
            return bool(value.get("auto_map")) or any(has_auto_map(item) for item in value.values())
        if isinstance(value, list):
            return any(has_auto_map(item) for item in value)
        return False

    names = ("config.json", "tokenizer_config.json") if include_tokenizer else ("config.json",)
    for name in names:
        path = model_dir / name
        if path.is_file() and has_auto_map(json.loads(path.read_text())):
            return True
    return False


def conv_state_layers(model: dict) -> bool:
    """Whether a model configuration has convolution or state-space layers."""
    text_model = model.get("text_config", model)
    linear = text_model.get("linear_attn_config", {})
    if (
        isinstance(linear, dict)
        and linear.get("kda_layers")
        and linear.get("short_conv_kernel_size")
    ):
        return True
    if text_model.get("mamba_d_conv") or text_model.get("mamba_d_state"):
        return True
    if text_model.get("linear_conv_kernel_dim") and "linear_attention" in text_model.get(
        "layer_types", []
    ):
        return True
    return any(
        isinstance(layer, str) and ("mamba" in layer.lower() or "ssm" in layer.lower())
        for layer in text_model.get("layer_types", [])
    )


def model_context_length(model: dict) -> int:
    """Context length of a model configuration."""
    text_model = model.get("text_config", model)
    return int(text_model.get("max_position_embeddings", 16384))


def model_facts(model_dir: str) -> dict:
    """Facts that discovery reads from a model directory."""
    import hashlib
    import json
    from pathlib import Path

    model_bytes = (Path(model_dir) / "config.json").read_bytes()
    model = json.loads(model_bytes)
    tokenizer_path = Path(model_dir) / "tokenizer_config.json"
    tokenizer = json.loads(tokenizer_path.read_text()) if tokenizer_path.is_file() else {}

    def custom_code(value: object) -> bool:
        if isinstance(value, dict):
            return bool(value.get("auto_map")) or any(custom_code(item) for item in value.values())
        if isinstance(value, list):
            return any(custom_code(item) for item in value)
        return False

    return {
        "model_sha256": hashlib.sha256(model_bytes).hexdigest(),
        "requires_trust_remote_code": custom_code(model) or custom_code(tokenizer),
        "conv_state_layers": conv_state_layers(model),
        "multimodal": any(key in model for key in ("vision_config", "audio_config")),
        "model_dtype": checkpoint_dtype(model),
        "max_model_len": model_context_length(model),
    }


def image_environment(variables: list, allowed: tuple, skipped: set) -> dict:
    """Image environment variables that a launch carries over."""
    withheld = (*SECRET_WORDS, "SKIP_COMPAT")
    environment = {}
    for name, value in variables:
        if name in skipped or any(word in name for word in withheld):
            continue
        if name.startswith(allowed) or name in ("LD_LIBRARY_PATH", "PYTHONPATH"):
            environment[name] = value
    return environment


def model_conv_state_layers(model_dir: Path) -> bool:
    """Whether the model in a directory has convolution or state-space layers."""
    return conv_state_layers(json.loads((model_dir / "config.json").read_text()))


def check_shared_memory(engine: EngineLauncher, role: str, args: list[str], budget: float) -> None:
    """Reject engine arguments whose memory fraction differs from the shared GPU budget."""
    value = engine.memory_fraction(args)
    if value is None:
        raise ValueError(f"{role}: shared GPU launch requires one memory-utilization argument")
    try:
        matches = float(value) == budget
    except (ValueError, TypeError):
        matches = False
    if not matches:
        raise ValueError(f"{role}: engine memory setting differs from shared GPU budget")


def container_model_file(model_dir: str, path: str) -> str:
    """Path of a model file as the container sees it."""
    model = Path(path)
    try:
        relative = model.parent.resolve().relative_to(model_dir) / model.name
    except ValueError:
        raise ValueError("NARWHAL_MODEL_PATH must name a file in NARWHAL_MODEL_DIR") from None
    return f"{MODEL_MOUNT}/{relative.as_posix()}"


def model_file_changed(plan: dict) -> bool:
    """Whether the model file of a plan moved or stopped being a regular file."""
    if not plan.get("model_sha256"):
        return False
    path = Path(plan["model_path"])
    if plan.get("backend") == "native":
        return not path.is_file()
    model_flag = plan_launcher(plan).launch_settings.model_flag
    try:
        if container_model_file(plan["model_dir"], str(path)) != option(plan["args"], model_flag):
            return True
        return not stat.S_ISREG(os.lstat(path).st_mode)
    except (OSError, ValueError):
        return True


def append_private(path: Path, data: str) -> None:
    """Append text to a file that only its owner can read."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as stream:
        stream.write(data)


def env_file_name(plan: dict) -> str:
    """Name of the environment file for the backend of a plan."""
    return "engine.env" if plan.get("backend") == "native" else "container.env"


def read_env(path: Path) -> dict[str, str]:
    """Variables of an environment file."""
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


ENV_SALT = "env.salt"


def env_digest(run: Path, plan: dict, *, create: bool = False) -> str:
    """Digest of a plan's environment file, keyed with the directory salt outside Kubernetes."""
    plain = digest(run / env_file_name(plan))
    if plan.get("backend") == "kubernetes":
        return plain
    secret = salt_file(run / ENV_SALT, create=create)
    if secret is None:
        raise ValueError(f"{run / ENV_SALT} is missing; prepare a fresh launch directory")
    return keyed_digest(secret, "sha256:" + plain)


def env_matches(run: Path, plan: dict) -> bool:
    """Whether the environment file still has the digest recorded in the plan."""
    recorded = plan.get("env_sha256")
    if not isinstance(recorded, str):
        return False
    if not recorded.startswith(KEYED):
        return digest(run / env_file_name(plan)) == recorded
    return hmac.compare_digest(env_digest(run, plan), recorded)


def launch_headers(run: Path, plan: dict) -> dict[str, str] | None:
    """Authorization header for requests to the engine, when it has an API key."""
    if plan.get("backend") == "kubernetes":
        named = plan.get("kubernetes", {}).get("api_key_secret")
        key = os.environ.get(API_KEY_ENV, "") if named else ""
        if named and not key:
            raise ValueError(f"the engine needs its API key; this container has no {API_KEY_ENV}")
    elif plan.get("backend") == "native":
        key = read_env(run / env_file_name(plan)).get(plan_launcher(plan).api_key_env, "")
    else:
        path = run / CREDENTIALS / plan_launcher(plan).api_key_env
        key = path.read_text() if path.exists() else ""
    return {"Authorization": f"Bearer {key}"} if key else None


def serving_command(run: Path, plan: dict) -> tuple[list[str], list[str]]:
    """Docker options and command of a serving container that reads its API key from a file."""
    directory = run / CREDENTIALS
    if not directory.is_dir():
        raise ValueError(f"{directory} is missing; prepare a fresh launch plan")
    mount = f"type=bind,src={directory},dst={credential_files.MOUNT},readonly"
    key = directory / plan_launcher(plan).api_key_env
    # A launch plan from an earlier release does not record whether the engine has an API key.
    keyed = plan.get("api_key", key.exists())
    if keyed and not key.exists():
        raise ValueError(f"required credential file {key} is missing; prepare a fresh launch plan")
    required = [key.name] if keyed else []
    return ["--mount", mount], credential_files.command(["python3", *plan["args"]], required)


def credentials(run: Path, plan: dict) -> set[str]:
    """Secrets to redact from the output of an engine."""
    found = {os.environ.get(API_KEY_ENV, ""), os.environ.get(ROUTER_TOKEN_ENV, "")}
    try:
        headers = launch_headers(run, plan) or {}
    except (OSError, ValueError):
        headers = {}
    found.add(headers.get("Authorization", "").removeprefix("Bearer "))
    return {value for value in found if value}


def build(
    record: dict, env: dict[str, str], output: Path, *, backend: str = "container"
) -> tuple[dict, dict[str, str]]:
    """Launch plan and engine environment built from a launch record."""
    if backend not in BACKENDS:
        raise ValueError(f"unsupported engine launch backend: {backend}")
    in_image = backend != "native"
    pod = backend == "kubernetes"
    runtime = record["runtime"]
    engine = launcher(runtime.get("backend"))
    engine.validate_runtime(runtime)
    role = record["role"]
    if not re.fullmatch(r"engine-[1-9][0-9]*", role):
        raise ValueError("select an engine role")
    node = role.split("-")[1]
    transfer = record["transfer"]
    if pod and transfer["transport"] not in ("ucx_rdma", "ucx_tcp"):
        raise ValueError(f"{role}: a Kubernetes engine transfers KV over ucx_rdma or ucx_tcp")
    if pod and record.get("shared_device") is not None:
        raise ValueError(f"{role}: a Kubernetes engine takes its GPUs whole, without shared_device")
    image = env["NARWHAL_ENGINE_IMAGE"] if in_image else ""
    if pod and not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image):
        raise ValueError(
            "NARWHAL_ENGINE_IMAGE must be a registry digest, <repository>@sha256:<hex>"
        )
    if backend == "container" and not re.fullmatch(
        r"(?:sha256:|[^\s]+@sha256:)[0-9a-f]{64}", image
    ):
        raise ValueError("NARWHAL_ENGINE_IMAGE must be an immutable image ID or registry digest")
    port = int(env["NARWHAL_ENGINE_PORT"])
    side_port = side_channel_port(env)
    attest_port = int(env["NARWHAL_ATTEST_PORT"])
    nccl = nccl_port(engine, runtime, env)
    ports = [port, side_port, attest_port, *([] if nccl is None else [nccl])]
    if any(not 1 <= p <= 65535 for p in ports) or len(set(ports)) != len(ports):
        named = f"engine, attestation and {engine.side_channel}"
        if nccl is not None:
            named = f"engine, attestation, {engine.side_channel} and NCCL"
        raise ValueError(f"{named} ports must be distinct valid TCP ports")
    source = POD_ADDRESS if pod else env[f"NARWHAL_NODE_{node}_IP"]
    endpoint = urlsplit(env[f"NARWHAL_NODE_{node}_URL"])
    if endpoint.scheme != "http" or endpoint.port != port or not endpoint.hostname:
        raise ValueError("the engine URL must select HTTP and NARWHAL_ENGINE_PORT")
    bind_host = (
        endpoint.hostname if not in_image else ("::" if ":" in endpoint.hostname else "0.0.0.0")
    )
    values = dict(runtime.get("environment", {}))
    if not pod:
        values.update(record["environment"])
    visibility = record["gpu_visibility_env"]
    gpu_tls = gpu_transport(role, transfer, visibility, pod=pod)
    rdma = transfer["transport"] == "ucx_rdma"
    values.update(
        {
            "UCX_TLS": f"{'rc' if rdma else 'tcp'},sm,self,{gpu_tls}",
            **({"UCX_SHM_DEVICES": "none"} if rdma or pod else {}),
            "UCX_TCP_PORT_RANGE": env["NARWHAL_UCX_TCP_PORT_RANGE"],
            **engine.engine_env(
                source, side_port, env.get("NARWHAL_ENGINE_API_KEY", ""), bind_host
            ),
        }
    )
    if any(any(c in value for c in "\r\n\0") for value in values.values()):
        raise ValueError("engine environment values must fit one line")
    hook_root = HOOK_MOUNT if in_image else str(output / "hook")
    values["PYTHONPATH"] = hook_root + (
        ":" + values["PYTHONPATH"] if values.get("PYTHONPATH") else ""
    )
    model_dir = str(Path(env["NARWHAL_MODEL_DIR"]).resolve())
    model_file = env.get("NARWHAL_MODEL_PATH")
    model_path = os.path.abspath(model_file or model_dir)
    if not in_image or model_file:
        if isinstance(engine, ModelFormats):
            engine.check_model(runtime, model_path)
        elif in_image or Path(model_path).is_file():
            label = engine_backend(runtime.get("backend")).label
            raise ValueError(f"{label} launches take a model directory, not a model file")
    if in_image:
        model_ref = container_model_file(model_dir, model_path) if model_file else MODEL_MOUNT
    else:
        model_ref = model_path
    if backend == "container" and ("," in model_dir or "," in str(output)):
        raise ValueError("container bind-mount paths must use comma-free names")
    name = f"narwhal-{role}-{uuid.uuid4().hex[:12]}"
    socket_dir = Path(KV_EVENTS_MOUNT) if pod else KV_EVENTS_ROOT / f"narwhal-{os.geteuid()}" / name
    kv_events = kv_events_policy(
        engine,
        runtime,
        socket_dir,
        KV_EVENTS_MOUNT if in_image else str(socket_dir),
    )
    ipc_peers = gpu_tls == "cuda" and (
        record.get("shared_device") is not None
        or len(values.get("CUDA_VISIBLE_DEVICES", "").split(",")) > len(record["gpu_ids"])
    )
    common = []
    if backend == "container":
        common = [
            "--network",
            "host",
            "--ipc",
            "host",
            "--ulimit",
            "memlock=-1:-1",
            "--env-file",
            str(output / "container.env"),
            "--mount",
            f"type=bind,src={model_dir},dst={MODEL_MOUNT},readonly",
            "--mount",
            f"type=bind,src={output / 'cache'},dst=/root/.cache",
            "--mount",
            f"type=bind,src={output / 'hook'},dst={HOOK_MOUNT},readonly",
        ]
        if kv_events is not None:
            common.extend(["--mount", f"type=bind,src={socket_dir},dst={KV_EVENTS_MOUNT}"])
        for device in record["accelerator_devices"] + transfer["devices"]:
            common.extend(["--device", device])
        if visibility == "CUDA_VISIBLE_DEVICES":
            common.extend(["--gpus", "all"])
            if ipc_peers:
                common.extend(["--pid", "host"])
        else:
            common.extend(["--security-opt", "seccomp=unconfined"])
    evict_peers = ipc_peers and ipc_cache_off(values.get("UCX_CUDA_IPC_CACHE"))
    args, connector = engine.serve(
        record,
        model=model_ref,
        served_name=env["NARWHAL_ENGINE_MODEL_NAME"],
        host=bind_host,
        port=port,
        kv_events=kv_events,
        evict_peers=evict_peers,
    )
    flag = engine.nccl_port_flag
    if flag is not None and flag not in args:
        args = [*args, flag, str(nccl)]
    config_files, config_args = engine.config_files(record, hook_root)
    reserved = sorted(HOOK_FILES)
    for file_name in config_files:
        if file_name in HOOK_FILES or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", file_name):
            raise ValueError(
                f"engine configuration file name {file_name!r} must start with an ASCII letter or "
                "digit, contain only ASCII letters, digits, '.', '_' or '-', and differ from "
                f"{', '.join(reserved[:-1])} or {reserved[-1]}"
            )
    args = [*args, *config_args]
    shared = record.get("shared_device")
    if shared is not None:
        if (
            record["gpu_visibility_env"] != "CUDA_VISIBLE_DEVICES"
            or len(record["gpu_ids"]) != 1
            or record["tensor_parallel_size"] != 1
        ):
            raise ValueError(f"{role}: shared allocation requires one CUDA GPU and TP=1")
        check_shared_memory(engine, role, args, shared["gpu_memory_utilization"])
    plan = {
        "role": role,
        **({"engine": runtime["backend"]} if "backend" in runtime else {}),
        "image": image,
        "model_dir": model_dir,
        "name": name,
        "common": common,
        "args": args,
        **({"config_files": config_files} if config_files else {}),
        "connector": connector,
        "kv_events": kv_events,
        "expected_packages": runtime["expected_packages"],
        **({"runtime_pins": pins} if (pins := engine.runtime_pins(runtime)) else {}),
        "endpoint": endpoint.geturl(),
        "served_model_name": env["NARWHAL_ENGINE_MODEL_NAME"],
        "attestation_port": attest_port,
        "side_channel_port": side_port,
        **({"nccl_port": nccl} if nccl is not None else {}),
        "ucx_tls": values["UCX_TLS"],
        "cuda_ipc_peers": ipc_peers,
        **({"shared_device": shared} if shared is not None else {}),
        "revision": env["NARWHAL_DEPLOYMENT_REVISION"],
    }
    if in_image and model_file:
        plan["model_path"] = model_path
    if pod:
        plan["backend"] = "kubernetes"
        name = f"NARWHAL_NODE_{node}_ATTESTATION_URL"
        route = urlsplit(env.get(name, ""))
        if (
            route.scheme != "http"
            or route.path != "/v1/attestation"
            or not route.hostname
            or route.port != attest_port
        ):
            raise ValueError(
                f"{name} must name the sidecar route, http://<pod>:<NARWHAL_ATTEST_PORT>"
                "/v1/attestation"
            )
        plan["attestation_url"] = route.geturl()
    if backend == "native":
        model_revision = env.get("NARWHAL_MODEL_REVISION", "")
        if not re.fullmatch(r"[0-9a-f]{40}|sha256:[0-9a-f]{64}", model_revision):
            raise ValueError(
                "NARWHAL_MODEL_REVISION must be a 40-character commit or SHA-256 digest"
            )
        plan.update(
            backend="native",
            model_path=model_ref,
            model_config_path=f"{model_dir}/config.json",
            model_revision=model_revision,
            python_executable=sys.executable,
        )
        if attestation_url := env.get(f"NARWHAL_NODE_{node}_ATTESTATION_URL"):
            plan["attestation_url"] = attestation_url
    return plan, values


def check_model_file(plan: dict, env: Mapping[str, str], backend: str) -> bool:
    """Whether the plan names a model file, after checks of its path and pin."""
    if "model_path" not in plan:
        return False
    path = Path(plan["model_path"])
    container = backend != "native"
    pinned = env.get("NARWHAL_MODEL_SHA256", "")
    if not path.is_file():
        if container:
            raise ValueError("NARWHAL_MODEL_PATH must name a file in NARWHAL_MODEL_DIR")
        if pinned:
            raise ValueError(
                "NARWHAL_MODEL_SHA256 pins a model file; set NARWHAL_MODEL_PATH to that file"
            )
        return False
    if container and path.is_symlink():
        raise ValueError(
            "NARWHAL_MODEL_PATH must name a regular file, not a symbolic link, because the "
            "container sees only NARWHAL_MODEL_DIR"
        )
    if container and not pinned:
        raise ValueError("set NARWHAL_MODEL_SHA256 to the SHA-256 of NARWHAL_MODEL_PATH")
    return True


def verify_model(plan: dict, env: Mapping[str, str], backend: str) -> ModelFiles:
    """Digests of the model files, checked against the digests pinned in the environment."""
    config = Path(env["NARWHAL_MODEL_DIR"]) / "config.json"
    if digest(config) != env["NARWHAL_MODEL_CONFIG_SHA256"]:
        raise ValueError(f"{config} differs from NARWHAL_MODEL_CONFIG_SHA256")
    names_file = check_model_file(plan, env, backend)
    files = model_files(plan)
    pinned = env.get("NARWHAL_MODEL_TREE_SHA256")
    if pinned and files.directory != pinned:
        raise ValueError("model directory files differ from NARWHAL_MODEL_TREE_SHA256")
    supplied = env.get("NARWHAL_MODEL_SHA256")
    if names_file and supplied and files.model_file != supplied:
        raise ValueError(f"{plan['model_path']} differs from NARWHAL_MODEL_SHA256")
    return files


def prepare(output: Path, env: dict[str, str], *, backend: str = "container") -> None:
    """Write a fresh launch directory with the plan, environment file and hooks of an engine."""
    source = Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"])
    record = json.loads(source.read_text())
    plan, values = build(record, env, output.resolve(), backend=backend)
    files = verify_model(plan, env, backend)
    plan["model_tree_sha256"] = files.tree
    pod = backend == "kubernetes"
    if pod:
        from . import kubernetes

        plan["kubernetes"] = kubernetes.pod_settings(env, record, plan)
        probe = kubernetes.runtime_probe(output.resolve(), plan, values)
    else:
        plan["model_status_sha256"] = files.status
    engine = plan_launcher(plan)
    capture = cache_capture(engine) is not None
    if capture:
        hook_source = Path(env["NARWHAL_CACHE_CAPTURE_HOOK"])
        hook_sha = env["NARWHAL_CACHE_CAPTURE_HOOK_SHA256"]
        if digest(hook_source) != hook_sha:
            raise ValueError("cache capture hook differs from its delivered hash")
    script = engine.runtime_script
    output.mkdir(mode=0o700, parents=True)
    if not pod:
        (output / "cache").mkdir(mode=0o700)
    (output / "hook").mkdir(mode=0o700)
    kv_events_directory(plan)
    if capture:
        write_private(output / "hook/sitecustomize.py", hook_source.read_text())
    write_private(output / "hook/launch_engine.py", script.read_text())
    for file_name, content in plan.get("config_files", {}).items():
        write_private(output / "hook" / file_name, content)
        (output / "hook" / file_name).chmod(0o644)
    if backend == "container":
        (output / CREDENTIALS).mkdir(mode=0o700)
        key = values.pop(engine.api_key_env, "")
        plan["api_key"] = bool(key)
        if key:
            write_private(output / CREDENTIALS / engine.api_key_env, key)
    env_file = env_file_name(plan)
    write_private(output / env_file, "".join(f"{k}={v}\n" for k, v in sorted(values.items())))
    plan.update(
        env_sha256=env_digest(output, plan, create=True),
        launch_sha256=digest(source),
        launcher_sha256=digest(script),
        launcher_code_sha256=code_digest(script),
    )
    if capture:
        plan.update(
            cache_capture_sha256=hook_sha, cache_capture_code_sha256=code_digest(hook_source)
        )
    plan["model_config_sha256"] = env["NARWHAL_MODEL_CONFIG_SHA256"]
    if files.model_file is not None:
        plan["model_sha256"] = files.model_file
    write_private(output / "launch.json", json.dumps(plan, indent=2) + "\n")
    write_private(output / "hook/launch.json", (output / "launch.json").read_text())
    for name in ("sitecustomize.py", "launch_engine.py", "launch.json"):
        if (output / "hook" / name).exists():
            (output / "hook" / name).chmod(0o644)
    (output / "hook").chmod(0o755)
    if pod:
        kubernetes.write_manifests(output, plan, probe)
        step = "review launch.json and kubernetes.json, then check the engine pod's records"
    else:
        check_name = "native runtime" if backend == "native" else "image"
        step = f"review launch.json and run the {check_name} check"
    print(f"Prepared {record['role']}; {step}.")


def _outside_model_dir(plan: dict) -> Path | None:
    if plan.get("backend") != "native" or not plan.get("model_path"):
        return None
    path = Path(os.path.abspath(plan["model_path"]))
    roots = {Path(plan["model_dir"]), Path(plan["model_dir"]).resolve()}
    inside = any(
        candidate.is_relative_to(root) for candidate in (path, path.resolve()) for root in roots
    )
    return None if inside else path


def _hashed_file(path: Path) -> tuple[str, str]:
    resolved = path.resolve(strict=True)
    before = resolved.stat()
    content = regular_file_digest(resolved)
    status = file_status(path.name, resolved.stat())
    if status != file_status(path.name, before):
        raise ValueError(f"model file changed during inspection: {path}")
    return content, json_digest(status)


def _contained(plan: dict) -> bool:
    return plan.get("backend") != "native"


def _combined(model_dir: str, outside: str | None) -> str:
    return model_dir if outside is None else json_digest([model_dir, outside])


class ModelFiles(NamedTuple):
    """Digests of the model files of a plan."""

    tree: str
    status: str
    directory: str
    model_file: str | None


def _manifest_file(manifest: dict, root: str, path: Path) -> str | None:
    roots = {Path(root), Path(root).resolve()}
    names = {
        candidate.relative_to(base).as_posix()
        for candidate in (path, path.resolve())
        for base in roots
        if candidate.is_relative_to(base)
    }
    return next((row["sha256"] for row in manifest["files"] if row["path"] in names), None)


def model_files(plan: dict) -> ModelFiles:
    """Content and status digests of the model directory and model file of a plan."""
    manifest = inspect_checkpoint(Path(plan["model_dir"]), contained=_contained(plan))
    directory = manifest["model_tree_sha256"]
    path = Path(os.path.abspath(plan["model_path"])) if plan.get("model_path") else None
    outside = _outside_model_dir(plan)
    if outside is None:
        model_file = None
        if path is not None and path.is_file():
            model_file = _manifest_file(manifest, plan["model_dir"], path)
            if model_file is None:
                raise ValueError(f"model file is excluded from the model file digest: {path}")
        return ModelFiles(directory, manifest["status_sha256"], directory, model_file)
    if outside.is_dir():
        extra = inspect_checkpoint(outside, contained=False)
        content, status = extra["model_tree_sha256"], extra["status_sha256"]
        model_file = None
    else:
        content, status = _hashed_file(outside)
        model_file = content
    return ModelFiles(
        _combined(directory, content),
        _combined(manifest["status_sha256"], status),
        directory,
        model_file,
    )


def _model_status(plan: dict) -> str:
    status = checkpoint_status(Path(plan["model_dir"]), contained=_contained(plan))
    outside = _outside_model_dir(plan)
    if outside is None:
        return status
    if outside.is_dir():
        return _combined(status, checkpoint_status(outside, contained=False))
    return _combined(status, json_digest(file_status(outside.name, outside.stat())))


def check_model_files(plan: dict) -> None:
    """Reject a plan whose model files changed after preparation."""
    if "model_status_sha256" not in plan:
        raise ValueError("the launch plan holds no model file digests. Prepare a fresh launch plan")
    try:
        status = _model_status(plan)
    except (OSError, ValueError) as exc:
        raise ValueError(f"model files unreadable: {exc}; prepare a fresh launch plan") from exc
    if status != plan["model_status_sha256"]:
        raise ValueError(
            "model files changed after launch preparation; prepare a fresh launch plan"
        )


def config_files_changed(run: Path, plan: dict) -> str | None:
    """Name of the first engine configuration file that differs from the plan."""
    for file_name, content in plan.get("config_files", {}).items():
        path = run / "hook" / file_name
        if not path.is_file() or path.read_text() != content:
            return file_name
    return None


def load(run: Path) -> dict:
    """Launch plan of a directory whose environment file is unchanged."""
    plan = json.loads((run / "launch.json").read_text())
    if not isinstance(plan, dict):
        raise ValueError(f"{run / 'launch.json'}: expected a JSON object")
    if not env_matches(run, plan):
        raise ValueError("engine environment changed; prepare a fresh launch directory")
    return plan
