import contextlib
import copy
import importlib
import io
import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx

from narwhal.backends import load as load_backend
from narwhal.backends import names
from narwhal.deployment.engine_launch import selected_launch
from narwhal.deployment.launch_engine.backend import EngineLauncher, cache_capture
from narwhal.deployment.launch_engine.check import check
from narwhal.deployment.launch_engine.plan import load, prepare
from narwhal.deployment.launch_engine.runtime import digest
from narwhal.deployment.launch_engine.start import start
from narwhal.engines.host_process import started_at_seconds
from narwhal.engines.kv_events import CacheEvent
from tests.deployment.fixtures import launcher_inputs
from tests.deployment.pod_fixtures import RDMA_TRANSFER, kubernetes_env
from tools.measurement import simulated_engine as sim


@dataclass(frozen=True)
class ContractFixtures:
    # A metrics scrape and the values the backend's mapping reads from it.
    metrics: str
    kv_capacity: int | None
    cache_block_tokens: int | None
    prefix_cache_hits: int
    transfer_totals: tuple[float, float] | None
    # Cache event batches as published, with the event type each one decodes to.
    kv_batches: list[tuple[bytes, list[type[CacheEvent] | None]]]
    malformed_kv_batch: bytes
    # A verified attestation payload and the limits the identity reader takes from it. Its
    # launch section is the producer launch that handoffs and role switches read.
    attestation: dict[str, Any]
    sequence_limit: int | None
    kv_lease: int | None
    # Handoff body fields that take a new random value for each request.
    handoff_random_fields: tuple[str, ...] = ()
    # A backend with a launcher sets each field in LAUNCH_FIELDS.
    memory_args: list[str] = field(default_factory=list)
    memory_fraction: str = ""
    launch_runtime: dict[str, Any] = field(default_factory=dict)
    # Stdout of the backend's runtime check probe for a launch plan.
    check_output: Callable[[dict], str] | None = None
    # Writes the evidence a started container's captures leave in an attempt directory, given
    # the launch directory, the attempt, the plan and the container ID.
    attestation_evidence: Callable[[Path, Path, dict, str], None] | None = None
    startup_log: str = ""
    # What the started engine answers its attestation captures, given an attempt that
    # attestation_evidence wrote.
    engine_answers: Callable[[Path], "EngineAnswers"] | None = None
    # Distributions an engine image reports to discovery, and the .env fields discovery reads.
    image_packages: dict[str, str] = field(default_factory=dict)
    discovery_settings: dict[str, str] = field(default_factory=dict)


LAUNCH_FIELDS = (
    "memory_args",
    "memory_fraction",
    "launch_runtime",
    "check_output",
    "attestation_evidence",
    "startup_log",
    "engine_answers",
)


def with_launcher() -> list[str]:
    return [name for name in names() if load_backend(name).launcher is not None]


def fixtures(backend: str) -> ContractFixtures:
    found = importlib.import_module(f"tests.backends.fixtures.{backend}").FIXTURES
    if load_backend(backend).launcher is not None:
        unset = [name for name in LAUNCH_FIELDS if not getattr(found, name)]
        if unset:
            raise TypeError(f"{backend} fixtures leave {', '.join(unset)} unset")
    return found


CONTAINER_ID = "c" * 64
# A capture attempt's directory name, as `capture` names one.
ATTEMPT = "20260101T000000Z-00000000"
# The serving container's State.StartedAt, and the process start /metrics reports for it.
CONTAINER_STARTED_AT = "2026-01-01T00:00:00.25Z"
CONTAINER_STARTED_S = 1767225600.25
MODEL_CONFIG = {
    "architectures": ["FixtureForCausalLM"],
    "num_attention_heads": 8,
    "num_key_value_heads": 8,
    "hidden_size": 512,
    "num_hidden_layers": 4,
}
SHARED_DEVICE = {
    "group": "example-host:GPU-fixture",
    "gpu_uuid": "GPU-fixture",
    "device_allowance": 0.9,
}
# Docker labels, request IDs and probe prompt prefixes are random per run.
RANDOM_HEX = re.compile(r"\b[0-9a-f]{32}\b")
RANDOM_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")


def _char_ids(value: object) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(type(item) is int and 32 <= item < 127 for item in value)
    )


def random_ids(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: random_ids(item) for key, item in value.items()}
    if isinstance(value, list):
        return [random_ids(item) for item in value]
    if isinstance(value, str):
        return RANDOM_UUID.sub("<uuid>", RANDOM_HEX.sub("<hex>", value))
    return value


def launch_record(runtime: dict, shared: dict | None, transfer: dict | None = None) -> dict:
    gpus = ["0"] if shared is not None else ["0", "1"]
    entry = {
        "accelerator": "synthetic-gpu",
        "gpu_ids": gpus,
        "tensor_parallel_size": len(gpus),
        "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
        "accelerator_devices": ["/dev/nvidiactl", *(f"/dev/nvidia{gpu}" for gpu in gpus)],
        "network_mode": "host",
        "transfer": transfer or {"transport": "ucx_tcp", "net_devices": "fabric0", "devices": []},
        "sources": dict.fromkeys(
            ("allocation", "devices", "transfer"), "synthetic approved launch record"
        ),
        "runtime": runtime,
        **({"shared_device": shared} if shared is not None else {}),
    }
    document = {
        "schema": "narwhal.engine-launch",
        "schema_version": 1,
        "engines": {"engine-1": entry},
    }
    return selected_launch(document, "engine-1", {})


def prepared(
    root: Path,
    launcher: EngineLauncher,
    fixture: ContractFixtures,
    *,
    backend: str = "container",
    transfer: dict | None = None,
    **environment: str,
) -> tuple[Path, dict, str]:
    """Prepare a two-GPU container or Kubernetes launch, or a native launch on a shared GPU.

    The Kubernetes launch transfers KV over RDMA, unless `transfer` names another.
    """
    _, env = launcher_inputs(root)
    config = root / "model" / "config.json"
    config.write_text(json.dumps(MODEL_CONFIG))
    env["NARWHAL_MODEL_CONFIG_SHA256"] = digest(config)
    capture = cache_capture(launcher)
    if capture is not None:
        env["NARWHAL_CACHE_CAPTURE_HOOK"] = str(capture.cache_hook)
        env["NARWHAL_CACHE_CAPTURE_HOOK_SHA256"] = digest(capture.cache_hook)
    runtime = copy.deepcopy(fixture.launch_runtime)
    shared = None
    chosen = transfer
    transfer = None
    if backend == "native":
        runtime["extra_args"] = [*runtime.get("extra_args", []), *fixture.memory_args]
        shared = {**SHARED_DEVICE, "gpu_memory_utilization": float(fixture.memory_fraction)}
        env.pop("NARWHAL_ENGINE_IMAGE")
        env["NARWHAL_MODEL_REVISION"] = "a" * 40
        env["NARWHAL_NODE_1_ATTESTATION_URL"] = "http://192.0.2.11:8010/v1/attestation"
    elif backend == "kubernetes":
        env = kubernetes_env(env)
        transfer = dict(chosen or RDMA_TRANSFER)
    env.update(environment)
    record = launch_record(runtime, shared, transfer)
    Path(env["NARWHAL_ENGINE_LAUNCH_CONFIG"]).write_text(json.dumps(record))
    run = root / "launch"
    with contextlib.redirect_stdout(io.StringIO()) as printed:
        prepare(run, env, backend=backend)
    return run, load(run), printed.getvalue()


class Stages:
    """Answer the subprocesses a launch runs: Docker commands and the runtime check probe."""

    def __init__(self, plan: dict, output: str) -> None:
        self.plan = plan
        self.output = output
        self.calls: list[dict] = []

    def __call__(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        environment = kwargs.get("env")
        self.calls.append(
            {
                # A probe script passed inline is recorded line by line.
                "command": [arg.splitlines() if "\n" in arg else arg for arg in command],
                "stage": kwargs.get("stage"),
                "log": str(kwargs.get("log")),
                **({} if environment is None else {"env": dict(sorted(environment.items()))}),
            }
        )
        stdout = self.output
        if command[:3] == ["docker", "image", "inspect"]:
            stdout = json.dumps([{"Id": self.plan["image"], "RepoDigests": []}])
        elif command[:2] in (["docker", "create"], ["docker", "start"]):
            stdout = CONTAINER_ID
        elif command[:2] == ["docker", "inspect"] and "{{.State.StartedAt}}" in command:
            stdout = CONTAINER_STARTED_AT
        return subprocess.CompletedProcess(command, 0, stdout, "")


def capture_attempt(run: Path) -> Path:
    """Return a capture attempt directory in the launch directory `run`."""
    attempt = run / "attestation" / ATTEMPT
    attempt.mkdir(parents=True)
    return attempt


def running_container(image_id: str) -> contextlib.AbstractContextManager:
    inspected = {
        "Id": CONTAINER_ID,
        "Image": image_id,
        "State": {"Running": True, "StartedAt": CONTAINER_STARTED_AT},
    }
    return patch(
        "narwhal.deployment.attestation_contract.evidence.subprocess.run",
        return_value=subprocess.CompletedProcess([], 0, json.dumps(inspected), ""),
    )


@dataclass(frozen=True)
class EngineAnswers:
    """What a started engine answers its attestation captures."""

    # JSON bodies, or text, by HTTP route.
    routes: dict[str, Any]
    # Stdout of each inspection script the captures run, by a tag the script's source holds.
    scripts: dict[str, str] = field(default_factory=dict)
    # Lines the runtime check's probe logged for the checked plan.
    check_log: str = ""


def started_container(root: Path, name: str) -> tuple[Path, Path]:
    """Start a container engine of backend `name` in `root`.

    Return its launch directory and an attempt, outside it, holding the captures the fixtures
    expect.
    """
    fixture = fixtures(name)
    launcher = load_backend(name).launcher
    assert launcher is not None and fixture.check_output is not None
    assert fixture.attestation_evidence is not None
    run, plan, _ = prepared(root, launcher(), fixture, native=False)
    stages = Stages(plan, fixture.check_output(plan))
    with (
        patch("narwhal.deployment.stages.run", side_effect=stages),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        check(run, plan)
        start(run, load(run))
    reference = root / "reference"
    reference.mkdir()
    fixture.attestation_evidence(run, reference, load(run), CONTAINER_ID)
    (reference / "startup.log").write_text(fixture.startup_log)
    return run, reference


class LiveContainer:
    """A started container as its attestation captures reach it.

    It answers Docker inspection, logs and exec, inspection containers of its image, and the
    engine's HTTP routes.
    """

    def __init__(self, run: Path, image_id: str, answers: EngineAnswers, startup_log: str) -> None:
        self.image_id = image_id
        self.answers = answers
        self.started_at = CONTAINER_STARTED_AT
        # Log text by the container start that wrote it.
        self.logs = [(CONTAINER_STARTED_AT, startup_log)]
        # Routes that answer 503 once.
        self.unavailable: set[str] = set()
        self.calls: list[dict] = []
        if answers.check_log:
            with (run / "image-check.log").open("a") as log:
                log.write(answers.check_log)

    def restart(self, started_at: str, log: str) -> None:
        self.started_at = started_at
        self.logs.append((started_at, log))

    def tagged(self, command: list[str]) -> list[str]:
        return [
            next((f"<script {tag}>" for tag in self.answers.scripts if tag in arg), arg)
            if "\n" in arg
            else arg
            for arg in command
        ]

    def script(self, command: list[str]) -> str:
        source = command[command.index("-c") + 1]
        [tag] = [tag for tag in self.answers.scripts if tag in source]
        return self.answers.scripts[tag]

    def run(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append({"command": self.tagged(command), "timeout": kwargs.get("timeout")})
        if command[:2] == ["docker", "logs"]:
            since = started_at_seconds(command[command.index("--since") + 1])
            text = "".join(log for start, log in self.logs if started_at_seconds(start) >= since)
            return subprocess.CompletedProcess(command, 0, text.encode(), None)
        if command[:3] == ["docker", "inspect", "--format"] and command[4] == CONTAINER_ID:
            if command[3] == "{{json .}}":
                state = {"Running": True, "StartedAt": self.started_at}
                stdout = json.dumps({"Id": CONTAINER_ID, "Image": self.image_id, "State": state})
            elif command[3] == "{{.State.Running}} {{.State.StartedAt}}":
                stdout = f"true {self.started_at}\n"
            else:
                raise AssertionError(f"unexpected inspection {command}")
        elif command[:3] == ["docker", "exec", "--env"] or command[:2] == ["docker", "exec"]:
            stdout = self.script(command)
        else:
            raise AssertionError(f"unexpected command {command}")
        return subprocess.CompletedProcess(command, 0, stdout, "")

    def stage(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append({"command": self.tagged(command), "stage": kwargs.get("stage")})
        if command[:2] != ["docker", "run"] or "--rm" not in command:
            raise AssertionError(f"unexpected stage {command}")
        return subprocess.CompletedProcess(command, 0, self.script(command), "")

    def route(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(
            {
                "request": f"{request.method} {path}",
                "authorized": request.headers.get("authorization", "").startswith("Bearer "),
            }
        )
        if path in self.unavailable:
            self.unavailable.discard(path)
            return httpx.Response(503, text="engine starting")
        body = self.answers.routes[path]
        if isinstance(body, str):
            return httpx.Response(200, text=body)
        return httpx.Response(200, json=body)

    @contextlib.contextmanager
    def serving(self) -> Any:
        client, asynchronous = httpx.Client, httpx.AsyncClient

        def connect(**kwargs: Any) -> httpx.Client:
            return client(transport=httpx.MockTransport(self.route), **kwargs)

        def connect_async(**kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(self.route)
            return asynchronous(**kwargs)

        with (
            patch("subprocess.run", side_effect=self.run),
            patch("narwhal.deployment.stages.run", side_effect=self.stage),
            patch("httpx.Client", connect),
            patch("httpx.AsyncClient", connect_async),
        ):
            yield self


class Engines:
    """Engines that answer each backend's routes as its simulated engine does.

    Each request is recorded. A rendezvous leg waits for its peer leg, and an engine serves
    only its live role, so a pair needs the backend's role switch first.
    """

    def __init__(self, backend: str, random_fields: tuple[str, ...]) -> None:
        self.protocol = sim.PROTOCOLS[backend]
        self.rooms = sim.Rooms(bootstrap_timeout_s=5.0)
        self.engines: dict[str, SimpleNamespace] = {}
        self.random_fields = random_fields
        self.calls: list[dict] = []
        self.answered: set[int] = set()
        self.values: dict[tuple[str, object], int] = {}

    def engine(self, host: str) -> SimpleNamespace:
        if host not in self.engines:
            self.engines[host] = SimpleNamespace(
                iid=host,
                port=8000,
                role="prefill",
                rooms=self.rooms,
                transfers=0,
                transfer_seconds=0.0,
            )
        return self.engines[host]

    def placeholder(self, name: str, value: object) -> str:
        number = self.values.setdefault((name, value), len(self.values) + 1)
        return f"<{name} {number}>"

    def masked(self, body: dict, prefix: str = "") -> dict:
        # A dotted name masks a field inside an object field.
        masked = {}
        for key, value in body.items():
            name = prefix + key
            if name in self.random_fields:
                masked[key] = self.placeholder(name, value)
            elif key in ("prompt", "prompt_token_ids") and _char_ids(value):
                # The simulated tokenizer gives one ID per character. The record holds the text it
                # read.
                masked[key] = f"<token IDs of {''.join(map(chr, value))!r}>"
            elif isinstance(value, dict):
                masked[key] = self.masked(value, name + ".")
            else:
                masked[key] = value
        return masked

    def recorded(self, request: httpx.Request, body: object) -> dict:
        if isinstance(body, dict):
            body = self.masked(body)
        headers = {
            name: request.headers[name]
            for name in ("authorization", "x-request-id")
            if name in request.headers
        }
        return random_ids(
            {
                "engine": request.url.host,
                "method": request.method,
                "path": request.url.raw_path.decode(),
                "headers": headers,
                "body": body,
            }
        )

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        engine = self.engine(request.url.host)
        body = json.loads(request.content) if request.content else None
        index = len(self.calls)
        self.calls.append({**self.recorded(request, body), "answered": set(self.answered)})
        try:
            return await self.reply(engine, request, body)
        finally:
            self.answered.add(index)

    async def reply(
        self, engine: SimpleNamespace, request: httpx.Request, body: Any
    ) -> httpx.Response:
        route = self.protocol.route(
            engine,
            request.method,
            request.url.path,
            request.content,
            request.url.query.decode(),
        )
        if route is None:
            refused = await self.protocol.admit(engine, body)
            if refused is None and body.get("stream"):
                refused = self.protocol.decode_error(body)
            route = refused
        if route is not None:
            return httpx.Response(
                route.status, content=route.body, headers={"content-type": route.content_type}
            )
        if body.get("stream"):
            chat = request.url.path.endswith("/chat/completions")
            ids = body.get("return_token_ids")
            frames = [
                {"index": 0, "delta": {"content": "Hi"}} if chat else {"index": 0, "text": "Hi"},
                {"index": 0, "delta": {}, "finish_reason": "length"}
                if chat
                else {"index": 0, "text": "", "finish_reason": "length"},
            ]
            if ids:
                frames[0]["token_ids"], frames[1]["token_ids"] = [7], []
            wire = "".join(
                "data: " + json.dumps({"id": "fixture", "choices": [frame]}) + "\n\n"
                for frame in frames
            )
            return httpx.Response(
                200, text=wire + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"}
            )
        rid = self.protocol.request_id(request.headers, body) or "fixture"
        reply = {
            "id": "fixture",
            "choices": [{"index": 0, "text": "t", "finish_reason": "length"}],
            **self.protocol.prefill_fields(engine, rid, body, 3),
        }
        return httpx.Response(200, json=reply)

    def _take(self) -> list[dict]:
        calls, self.calls = self.calls, []
        self.answered.clear()
        return calls

    def take(self) -> list[dict]:
        return [strip(call) for call in self._take()]

    def handoff(self) -> dict:
        """Return the control calls, each leg, and whether decode started after prefill ended."""
        calls = self._take()
        legs = [i for i, call in enumerate(calls) if call["path"].startswith("/v1/")]
        prefill = [i for i in legs if not (calls[i]["body"] or {}).get("stream")]
        decode = [i for i in legs if (calls[i]["body"] or {}).get("stream")]
        if len(prefill) != 1 or len(decode) != 1:
            raise AssertionError(f"expected one prefill and one decode leg: {calls}")
        sequential = prefill[0] in calls[decode[0]]["answered"]
        return {
            "control": [strip(call) for i, call in enumerate(calls) if i not in legs],
            "prefill": strip(calls[prefill[0]]),
            "decode": strip(calls[decode[0]]),
            "order": "prefill completes before decode" if sequential else "legs overlap",
        }


def strip(call: dict) -> dict:
    return {key: value for key, value in call.items() if key != "answered"}
