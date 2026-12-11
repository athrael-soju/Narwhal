"""Serve and check commands that run inside the SGLang engine image."""

from __future__ import annotations

import argparse
import atexit
import importlib.abc
import importlib.util
import json
import logging
import os
import runpy
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

LAUNCHER = Path(__file__)
BOOTSTRAP_PORT_ENV = "NARWHAL_SGLANG_BOOTSTRAP_PORT"
API_KEY_ENV = "NARWHAL_SGLANG_API_KEY"
SETTINGS_TAG = "NARWHAL_IMAGE_RUNTIME="


def server_args(args: list[str], environ: dict[str, str]) -> list[str]:
    """Server arguments with the bootstrap port from the environment."""
    return [*args, "--disaggregation-bootstrap-port", environ[BOOTSTRAP_PORT_ENV]]


def serve(args: list[str]) -> None:
    """Run the SGLang server with kept Mooncake registrations and a redacted API key.

    The engine key is also the admin key, which SGLang requires on `/pd_role_switch` and,
    once an admin key is set, on `/flush_cache`.
    """
    environ = dict(os.environ)
    key = environ.pop(API_KEY_ENV, "")
    arguments = server_args(args, environ)
    os.environ.clear()
    os.environ.update(registration_environment(environ))
    keep_mooncake_registrations()
    warm_up_sampling()
    if key:
        redact_output(key)
    keys = ["--api-key", key, "--admin-api-key", key] if key else []
    sys.argv = ["sglang.launch_server", *arguments, *keys]
    runpy.run_module("sglang.launch_server", run_name="__main__", alter_sys=True)


REDACTED = "[REDACTED]"


def redact_output(key: str) -> None:
    """Redact the API key from the logs and the standard streams."""
    secrets = sorted({key, repr(key)[1:-1], json.dumps(key)[1:-1]}, key=len, reverse=True)
    make_record = logging.getLogRecordFactory()

    def record(*args: Any, **kwargs: Any) -> logging.LogRecord:
        made = make_record(*args, **kwargs)
        try:
            message = made.getMessage()
        except Exception:
            return made
        if any(secret in message for secret in secrets):
            made.msg, made.args = redact(message, secrets), ()
        return made

    logging.setLogRecordFactory(record)
    for name in ("stdout", "stderr"):
        stream = RedactingStream(getattr(sys, name), secrets)
        setattr(sys, name, stream)
        atexit.register(stream.finish)


def redact(text: str, secrets: list[str]) -> str:
    """Text with each secret replaced."""
    for secret in secrets:
        text = text.replace(secret, REDACTED)
    return text


class RedactingStream:
    """Text stream that redacts secrets, also when a write splits one."""

    def __init__(self, stream: Any, secrets: list[str]) -> None:
        self._stream = stream
        self._secrets = secrets
        self._pending = ""
        self._lock = threading.RLock()

    def write(self, text: str) -> int:
        """Write the text, holding back a tail that may start a secret."""
        with self._lock:
            pending = redact(self._pending + text, self._secrets)
            held = max(
                (
                    size
                    for secret in self._secrets
                    for size in range(min(len(secret) - 1, len(pending)), 0, -1)
                    if pending.endswith(secret[:size])
                ),
                default=0,
            )
            self._pending = pending[len(pending) - held :]
            if held < len(pending):
                self._stream.write(pending[: len(pending) - held])
        return len(text)

    def writelines(self, lines: Any) -> None:
        """Write each line through the redaction."""
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        """Flush the wrapped stream."""
        with self._lock:
            self._stream.flush()

    def finish(self) -> None:
        """Write the tail held back and flush."""
        with self._lock:
            if self._pending:
                self._stream.write(self._pending)
                self._pending = ""
            self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


SITE_HOOK = (
    "import launch_engine\n"
    "launch_engine.keep_mooncake_registrations()\n"
    "launch_engine.run_next_sitecustomize(__file__)\n"
)
MOONCAKE_MODULE = "sglang.srt.disaggregation.mooncake.conn"
METADATA_MODULE = "sglang.srt.disaggregation.utils"
ROLE_SWITCH_MODULE = "sglang.srt.disaggregation.role_switch"
DECODE_MODULE = "sglang.srt.disaggregation.decode"
SERVER_MODULE = "sglang.srt.entrypoints.http_server"
REGISTRATION_TARGETS = (
    (
        MOONCAKE_MODULE,
        "MooncakeKVManager",
        ("_registerable_regions", "register_buffer_to_engine", "deregister_buffer_to_engine"),
    ),
    (METADATA_MODULE, "MetadataBuffers", ("__init__",)),
    (ROLE_SWITCH_MODULE, None, ("_reject_reason",)),
    (DECODE_MODULE, "DecodeTransferQueue", ("has_pending_deferred_releases",)),
)
PENDING_RELEASES = "instance is not idle; deferred KV releases are pending"


def registration_environment(environ: dict[str, str]) -> dict[str, str]:
    """Environment with a site hook that keeps the registrations in child processes."""
    site = Path(tempfile.mkdtemp(prefix="narwhal-sglang-site-"))
    (site / "sitecustomize.py").write_text(SITE_HOOK)
    path = environ.get("PYTHONPATH")
    return {**environ, "PYTHONPATH": f"{site}:{path}" if path else str(site)}


def run_next_sitecustomize(own: str) -> None:
    """Run the next sitecustomize module on the path."""
    own_directory = Path(own).resolve().parent
    for entry in sys.path:
        if not entry or Path(entry).resolve() == own_directory:
            continue
        candidate = Path(entry) / "sitecustomize.py"
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("_narwhal_next_sitecustomize", candidate)
            if spec is not None and spec.loader is not None:
                spec.loader.exec_module(importlib.util.module_from_spec(spec))
            return


def missing_registration_targets(sglang_root: Path) -> list[str]:
    """SGLang functions that the registration patches replace and the installed sources lack."""
    import ast

    missing = []
    for module, owner, functions in REGISTRATION_TARGETS:
        source = sglang_root.joinpath(*module.split(".")[1:]).with_suffix(".py")
        try:
            tree = ast.parse(source.read_text())
        except (OSError, SyntaxError):
            missing.append(module)
            continue
        body: list[ast.stmt] | None = tree.body
        if owner is not None:
            classes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == owner]
            body = classes[0].body if classes else None
        if body is None:
            missing.append(f"{module}.{owner}")
            continue
        defined = {n.name for n in body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}
        prefix = f"{module}.{owner}" if owner else module
        missing += [f"{prefix}.{name}" for name in functions if name not in defined]
    return missing


def keep_mooncake_registrations() -> None:
    """Patch SGLang on import to keep Mooncake memory registrations across role switches."""
    registered: set[tuple[int, int]] = set()
    buffers: dict[str, Any] = {}
    lock = threading.Lock()

    def report(message: str) -> None:
        print(f"narwhal: {message}", file=sys.stderr, flush=True)

    def patch_manager(module: Any) -> None:
        manager = getattr(module, "MooncakeKVManager", None)
        if manager is None or not all(
            hasattr(manager, name) for name in REGISTRATION_TARGETS[0][2]
        ):
            report(
                "Mooncake registrations are not kept: this SGLang has no matching MooncakeKVManager"
            )
            return

        def register_buffer_to_engine(self: Any) -> None:
            with lock:
                regions = [r for r in self._registerable_regions() if r not in registered]
                if regions:
                    pointers, lengths = zip(*regions, strict=True)
                    self.engine.batch_register(list(pointers), list(lengths))
                    registered.update(regions)

        def deregister_buffer_to_engine(self: Any) -> None:
            if hasattr(self, "connection_pool"):
                with self.connection_lock:
                    self.connection_pool.clear()

        manager.register_buffer_to_engine = register_buffer_to_engine
        manager.deregister_buffer_to_engine = deregister_buffer_to_engine
        report("Mooncake registrations are kept across role switches")

    def patch_metadata(module: Any) -> None:
        allocate = getattr(module, "MetadataBuffers", None)
        if allocate is None:
            report("metadata buffers are reallocated: this SGLang has no MetadataBuffers")
            return

        initialize = allocate.__init__

        def kept(cls: type, *args: Any, **kwargs: Any) -> Any:
            key = repr((args, sorted(kwargs.items())))
            with lock:
                if key not in buffers:
                    made: Any = object.__new__(cls)
                    initialize(made, *args, **kwargs)
                    buffers[key] = made
                return buffers[key]

        def initialized(self: Any, *args: Any, **kwargs: Any) -> None:
            """Leave a kept instance as `kept` initialized it."""

        # SGLang 1.0 reads class attributes of MetadataBuffers, so the class stays in place.
        allocate.__new__ = staticmethod(kept)
        allocate.__init__ = initialized

    def patch_role_switch(module: Any) -> None:
        reject = getattr(module, "_reject_reason", None)
        if reject is None:
            report("role switches do not wait for deferred KV releases: no _reject_reason")
            return

        def reject_reason(scheduler: Any, new_role: str) -> Any:
            rejection = reject(scheduler, new_role)
            queue = getattr(scheduler, "disagg_decode_transfer_queue", None)
            if rejection is None and queue is not None and queue.has_pending_deferred_releases():
                return PENDING_RELEASES, True
            return rejection

        module._reject_reason = reject_reason

    sys.meta_path.insert(
        0,
        PatchFinder(
            {
                MOONCAKE_MODULE: patch_manager,
                METADATA_MODULE: patch_metadata,
                ROLE_SWITCH_MODULE: patch_role_switch,
            }
        ),
    )


def warm_up_sampling() -> None:
    """Patch SGLang on import to compile its softmax kernels before the server reports healthy."""

    def patch_server(module: Any) -> None:
        send = getattr(module, "_send_disaggregation_warmup_requests", None)
        if send is None:
            print(
                "narwhal: the first request above temperature 0 may stall: "
                "this SGLang has no _send_disaggregation_warmup_requests",
                file=sys.stderr,
                flush=True,
            )
            return

        async def send_sampled(
            url: str, headers: dict[str, str], ssl_verify: bool | str, timeout: int
        ) -> list[int]:
            statuses = await send(url=url, headers=headers, ssl_verify=ssl_verify, timeout=timeout)
            sampled = [
                module.requests.post(
                    f"{url}/generate",
                    json={
                        "sampling_params": {
                            "temperature": 1.0,
                            "max_new_tokens": 8,
                            "ignore_eos": True,
                        },
                        "bootstrap_host": module.FAKE_BOOTSTRAP_HOST,
                        "bootstrap_room": rank,
                        "input_ids": [10, 11, 12, 13],
                        "routed_dp_rank": rank,
                    },
                    headers=headers,
                    verify=ssl_verify,
                    timeout=timeout,
                ).status_code
                for rank in range(len(statuses))
            ]
            return [*statuses, *sampled]

        module._send_disaggregation_warmup_requests = send_sampled

    sys.meta_path.insert(0, PatchFinder({SERVER_MODULE: patch_server}))


class PatchFinder(importlib.abc.MetaPathFinder):
    """Import finder that patches named modules when SGLang loads them."""

    def __init__(self, patches: dict[str, Any]) -> None:
        self.patches = patches
        self.searching: set[str] = set()
        self.lock = threading.Lock()

    def find_spec(self, name: str, path: Any = None, target: Any = None) -> Any:
        """Spec of a named module with a loader that patches it."""
        with self.lock:
            if name not in self.patches or name in self.searching:
                return None
            self.searching.add(name)
        try:
            spec = importlib.util.find_spec(name)
        finally:
            with self.lock:
                self.searching.discard(name)
        if spec is None or spec.loader is None:
            return spec
        execute = spec.loader.exec_module
        patch = self.patches[name]

        def exec_module(module: Any) -> None:
            execute(module)
            patch(module)

        spec.loader.exec_module = exec_module  # type: ignore[method-assign]
        return spec


def ships_code(directory: Path) -> bool:
    """Whether a model directory names custom code in its configuration."""

    def has_auto_map(value: object) -> bool:
        if isinstance(value, dict):
            return bool(value.get("auto_map")) or any(has_auto_map(item) for item in value.values())
        if isinstance(value, list):
            return any(has_auto_map(item) for item in value)
        return False

    for name in ("config.json", "tokenizer_config.json"):
        path = directory / name
        if path.is_file() and has_auto_map(json.loads(path.read_text())):
            return True
    return False


def settings(expected: dict[str, str], args: list[str]) -> dict:
    """Version and cache settings of the image, after checking its packages and patch targets."""
    import importlib.metadata as metadata

    observed = {name: metadata.version(name) for name in expected}
    if any(
        (found if "+" in expected[name] else found.split("+", 1)[0]) != expected[name]
        for name, found in observed.items()
    ):
        raise ValueError(f"image package versions differ: {json.dumps(observed)}")
    import sglang  # type: ignore[import-not-found]
    from sglang.srt.server_args import ServerArgs  # type: ignore[import-not-found]

    parser = argparse.ArgumentParser()
    ServerArgs.add_cli_args(parser)
    parsed = parser.parse_args([*args, "--disaggregation-bootstrap-port", "1"])
    tokenizer = parsed.tokenizer_path
    if (
        tokenizer
        and tokenizer != parsed.model_path
        and not parsed.trust_remote_code
        and ships_code(Path(tokenizer))
    ):
        raise ValueError("Tokenizer metadata requires --trust-remote-code in the launch record")
    if missing := missing_registration_targets(Path(sglang.__file__).parent):
        raise ValueError(
            "this SGLang lacks what the Mooncake registration fix replaces: " + ", ".join(missing)
        )
    events = json.loads(parsed.kv_events_config) if parsed.kv_events_config else None
    return {
        "sglang_version": sglang.__version__,
        "prefix_caching": not parsed.disable_radix_cache,
        "kv_events": None
        if events is None
        else {key: events.get(key) for key in ("endpoint", "replay_endpoint")},
    }


def build_parser() -> argparse.ArgumentParser:
    """Argument parser of the SGLang launcher commands."""
    parser = argparse.ArgumentParser(
        description="Run the SGLang server or check the engine image. serve passes the "
        "arguments after it to the SGLang server, without parsing them."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    description = (
        "Check the package versions of the engine image and print the SGLang version and the "
        "cache settings, as JSON after NARWHAL_IMAGE_RUNTIME=."
    )
    check = sub.add_parser("_check", help=description, description=description)
    check.add_argument("expected", help="JSON object of the package versions the image must have")
    check.add_argument("arguments", help="JSON list of the server arguments of the launch")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the serve or the check command."""
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["serve"]:
        serve(argv[1:])
        return 0
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = settings(json.loads(args.expected), json.loads(args.arguments))
    except (ValueError, ImportError, SystemExit) as error:
        parser.exit(1, f"narwhal-engine: {args.command}: {error}\n")
    print(SETTINGS_TAG + json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
