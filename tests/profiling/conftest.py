"""Fixtures for the profiling tests: fake engines, profile rows and fleet configs."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from narwhal.backends import load as load_backend
from narwhal.config import SLO, EngineSpec, FleetConfig
from narwhal.config.model import EngineContract
from narwhal.contracts import PROFILES, versioned
from narwhal.engines.attestation import AttestationDocument, EngineIdentity, make_attestation
from narwhal.engines.validation import validation_pairs
from narwhal.profiling.calibration import SCHEMA, candidate_deadline
from narwhal.profiling.generation import identity_generation
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.provenance import stamp

Row = dict[str, Any]


@pytest.fixture(autouse=True, scope="session")
def loaded_modules() -> None:
    """Backends, provenance stamp and HTTP transport loaded once for the session."""
    for name in ("vllm", "sglang", "trtllm"):
        load_backend(name)
    stamp()
    httpx.AsyncHTTPTransport()


COMPLETE_CONTRACT = EngineContract(
    engine_version="1.0.0",
    image_digest="sha256:" + "a" * 64,
    transfer_version="2.0",
    connector_version=2,
    model_architecture="TestForCausalLM",
    model_dtype="bfloat16",
    kv_heads=8,
    head_size=128,
    hidden_layers=32,
    attention_backend="TEST_ATTN",
    kv_cache_dtype="auto",
    cross_layers_blocks=False,
    hybrid_kv_cache_manager=False,
    connector="NixlConnector",
    kv_role="kv_both",
    transfer_mode="pull",
    speculative_config="none",
)


def write_limits(tmp_path: Path, engines: dict[str, int]) -> Path:
    """Write a profiling limits file."""
    path = tmp_path / "limits.json"
    path.write_text(
        json.dumps({"schema": "narwhal.profiling-limits", "schema_version": 1, "engines": engines})
    )
    return path


def measured(iid: str = "e0", **changes: Any) -> Row:
    """Row of a measured profile, with the given fields changed."""
    row: Row = {
        "iid": iid,
        "generation_digest": "sha256:" + "0" * 64,
        "ttft_a": 1e-8,
        "ttft_b": 1e-4,
        "ttft_c": 0.01,
        "tpot_slope": 1e-6,
        "tpot_intercept": 0.01,
        "tpot_request_slope": 1e-3,
        "kv_capacity_tokens": 100_000,
        "decode_min_requests": 1,
        "decode_max_requests": 32,
        "decode_min_kv_tokens": 100,
        "decode_max_kv_tokens": 50_000,
        "decode_fit_mape": 0.01,
        "decode_cv_mape": 0.02,
    }
    row.update(changes)
    return row


def colocated(iid: str, group: str, prefill: int, decode: int, role: str, **changes: Any) -> Row:
    """Row of a profile measured in a shared-device group at a role mix."""
    return measured(
        iid,
        colocated_group=group,
        colocated_target_role=role,
        colocated_prefill_engines=prefill,
        colocated_decode_engines=decode,
        colocated_prefill_rps=0.5,
        colocated_decode_rps=0.25,
        **changes,
    )


def store_document(*rows: Row, **extra: Any) -> dict[str, Any]:
    """Profile store document with the given rows."""
    return versioned(PROFILES, {"meta": {}, "profiles": list(rows), **extra})


NOMINAL = {
    "prefill_token_s": 1e-4,
    "token_interval_s": 0.02,
    "kv_capacity_tokens": 8000,
    "max_requests": 16,
}


def write_source(directory: Path, *rows: Row, evidence: bool = True) -> Path:
    """Write a profile store and its sample sidecar in a directory."""
    directory.mkdir(parents=True, exist_ok=True)
    store = ProfileStore(directory / "profiles.json", load=False)
    for row in rows:
        store.put(Profile(**row))
    engines = {row["iid"]: {"profile": asdict(Profile(**row))} for row in rows if evidence}
    (directory / "profiles.samples.json").write_text(json.dumps({"engines": engines}))
    return store.path


@pytest.fixture
def write_store(tmp_path: Path) -> Callable[..., Path]:
    """Write a profile store file from rows."""

    def write(*rows: Row, path: Path | None = None, **extra: Any) -> Path:
        target = path or tmp_path / "profiles.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(store_document(*rows, **extra)))
        return target

    return write


def fleet_config(tmp_path: Path, *iids: str, **settings: Any) -> FleetConfig:
    """Fleet config with attested engines and a profile path in the test directory."""
    engines = [
        EngineSpec(iid, f"http://{iid}:8000", attestation_url=f"http://{iid}:8000/v1/attestation")
        for iid in iids or ("e0", "e1")
    ]
    return FleetConfig(
        model="m",
        engines=engines,
        slo=SLO(ttft_s=2.0, tpot_s=0.1),
        profiles_path=tmp_path / "profiles.json",
        **settings,
    )


def fleet_document(tmp_path: Path, *iids: str, **sections: Any) -> dict[str, Any]:
    """Fleet file document with decode engines."""
    return {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": "m",
        "engines": [
            {"iid": iid, "url": f"http://{iid}:8000", "role": "decode"}
            for iid in iids or ("e0", "e1")
        ],
        "slo": {"ttft_s": 2.0, "tpot_s": 0.1},
        "profiles": {"path": str(tmp_path / "profiles.json")},
        **sections,
    }


@pytest.fixture
def fleet_file(tmp_path: Path) -> Callable[..., Path]:
    """Write a fleet file in the test directory."""

    def write(*iids: str, **sections: Any) -> Path:
        path = tmp_path / "fleet.json"
        path.write_text(json.dumps(fleet_document(tmp_path, *iids, **sections)))
        return path

    return write


class Clock:
    """Fake monotonic clock, advanced by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        """Current time."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Move the clock forward."""
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Fake clock at t=1000 s in place of time.monotonic."""
    fake = Clock()
    monkeypatch.setattr(time, "monotonic", fake)
    return fake


async def pass_turn() -> None:
    """Let the event loop run one turn."""
    loop = asyncio.get_running_loop()
    turn = loop.create_future()
    loop.call_soon(turn.set_result, None)
    await turn


def words(text: str) -> int:
    """Number of words in a text, which the fake engine counts as tokens."""
    return len(text.split())


@dataclass
class FakeEngine:
    """Fake vLLM engine that charges its prefill and decode time to the fake clock."""

    iid: str
    clock: Clock | None = None
    max_model_len: int = 8192
    start: float = 1000.0
    version: str = "0.1"
    kv_capacity: int | None = None
    block_size: int | None = None
    prefix_cache: bool = False
    statuses: dict[str, int] = field(default_factory=dict)
    attestation: dict[str, Any] | None = None
    stream_body: bytes | None = None
    # A token interval is 5 ms plus 1 ms per stream plus 1 µs per resident token.
    interval: Callable[[int, int], float] = lambda streams, resident: (
        0.005 + 1e-3 * streams + 1e-6 * resident
    )
    hits: int = 0
    streams: int = 0
    resident: int = 0
    salts: dict[str, str] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)

    def charge(self, seconds: float) -> None:
        """Advance the fake clock by the time that a request takes."""
        if self.clock is not None:
            self.clock.advance(seconds)

    # Prefill takes 10 ms plus 0.1 ms per token plus 10 ns per token squared.
    @staticmethod
    def prefill_s(tokens: int) -> float:
        """Prefill time of a prompt on the fake engine."""
        return 0.01 + 1e-4 * tokens + 1e-8 * tokens * tokens

    def metrics(self) -> str:
        """Metrics page of the engine."""
        lines = [f"process_start_time_seconds {self.start}"]
        if self.kv_capacity is not None:
            lines.append(f'vllm:cache_config_info{{kv_cache_size_tokens="{self.kv_capacity}"}} 1')
        if self.block_size is not None:
            lines.append(f'vllm:cache_config_info{{block_size="{self.block_size}"}} 1')
        if self.prefix_cache:
            lines.append(f"vllm:prefix_cache_hits_total {self.hits}")
        return "\n".join(lines) + "\n"

    async def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one engine request."""
        self.requests.append(request)
        path = request.url.path
        if path in self.statuses:
            return httpx.Response(self.statuses[path], text="refused")
        if request.method == "GET":
            return {
                "/health": lambda: httpx.Response(200),
                "/version": lambda: httpx.Response(200, json={"version": self.version}),
                "/metrics": lambda: httpx.Response(200, text=self.metrics()),
                "/v1/attestation": lambda: httpx.Response(200, json=self.attestation),
            }[path]()
        body = json.loads(request.content)
        tokens = words(body["prompt"])
        if path == "/tokenize":
            return httpx.Response(200, json={"count": tokens, "max_model_len": self.max_model_len})
        if body.get("stream") and self.stream_body is not None:
            return httpx.Response(200, content=self.stream_body)
        if body.get("stream"):
            return httpx.Response(200, content=self.stream(tokens, body["max_tokens"]))
        cached = self.cached_tokens(body)
        self.charge(self.prefill_s(tokens) - (self.prefill_s(cached) if cached else 0.0))
        usage = {"prompt_tokens": tokens, "completion_tokens": body["max_tokens"]}
        choice = {"text": "x", "finish_reason": "length"}
        return httpx.Response(200, json={"choices": [choice], "usage": usage})

    def cached_tokens(self, body: dict[str, Any]) -> int:
        """Tokens of a prompt served from the prefix cache, counted as hits."""
        salt, prompt = body.get("cache_salt", ""), body["prompt"]
        earlier = self.salts.get(salt)
        self.salts[salt] = prompt
        if not self.prefix_cache or earlier is None or not prompt.startswith(earlier):
            return 0
        self.hits += words(earlier)
        return words(earlier)

    async def stream(self, prompt: int, tokens: int) -> AsyncIterator[bytes]:
        """Decode stream that charges one token interval for each token."""
        self.streams += 1
        self.resident += prompt
        for index in range(tokens):
            await pass_turn()
            self.charge(self.interval(self.streams, self.resident) / self.streams)
            self.resident += 1
            finish = "length" if index == tokens - 1 else None
            chunk = {"choices": [{"text": "x", "token_ids": [index], "finish_reason": finish}]}
            yield f"data: {json.dumps(chunk)}\n\n".encode()
        self.streams -= 1
        self.resident -= prompt + tokens
        yield b"data: [DONE]\n\n"


class Engines(dict[str, FakeEngine]):
    """Fake engines by ID, created on first use."""

    def __init__(self, clock: Clock | None) -> None:
        super().__init__()
        self.clock = clock

    def __missing__(self, iid: str) -> FakeEngine:
        engine = self[iid] = FakeEngine(iid, self.clock)
        return engine

    async def handle(self, request: httpx.Request) -> httpx.Response:
        """Send a request to the engine named by its host."""
        return await self[request.url.host].handle(request)

    @property
    def transport(self) -> httpx.MockTransport:
        """Mock transport that serves every engine."""
        return httpx.MockTransport(self.handle)

    def attest(self, iid: str, launch: dict[str, Any] | None = None, **contract: Any) -> None:
        """Give an engine an attestation under the complete contract."""
        engine = self[iid]
        terms = EngineContract(**{**COMPLETE_CONTRACT.fields(), **contract})
        sources = {
            name: "test"
            for name, value in terms.fields().items()
            if isinstance(value, bool) or value not in (None, "", 0)
        }
        document = AttestationDocument(terms, sources, launch)
        identity = EngineIdentity(engine.version, engine.start)
        engine.attestation = make_attestation(document, identity)

    def digest(self, iid: str) -> str:
        """Generation digest of an engine in a fleet without a contract."""
        engine = self[iid]
        return identity_generation(EngineIdentity(engine.version, engine.start)).digest


@pytest.fixture
def engines() -> Engines:
    """Fake engines without a clock."""
    return Engines(None)


@pytest.fixture
def timed_engines(clock: Clock) -> Engines:
    """Fake engines that advance the fake clock."""
    return Engines(clock)


@pytest.fixture
def routed(monkeypatch: pytest.MonkeyPatch) -> Callable[[httpx.AsyncBaseTransport], None]:
    """Route each httpx.AsyncClient that has no transport to the given transport."""

    def route(transport: httpx.AsyncBaseTransport) -> None:
        original = httpx.AsyncClient

        class Routed(original):  # type: ignore[valid-type,misc]
            def __init__(self, *args: Any, transport: Any = None, **options: Any) -> None:
                super().__init__(*args, transport=transport or default, **options)

        default = transport
        monkeypatch.setattr(httpx, "AsyncClient", Routed)

    return route


def calibration_document(
    cfg: FleetConfig, engines: Engines, samples: int = 100, lengths: tuple[int, ...] = (100,)
) -> dict[str, Any]:
    """Complete calibration document of a fleet."""
    timings = [0.1 + index / 1000 for index in range(samples)]
    p99, maximum, candidate = candidate_deadline(timings)
    groups: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []
    for producer, consumer in validation_pairs(cfg.engines, mesh=True):
        for length in lengths:
            key = {"producer": producer, "consumer": consumer, "target_input_tokens": length}
            groups.append(
                key
                | {"completed": samples, "failed": 0, "p99_seconds": p99}
                | {"maximum_seconds": maximum, "candidate_deadline_s": candidate}
            )
            attempts.extend(
                key
                | {"attempt": index, "round": 1, "status": "completed"}
                | {"first_token_seconds": seconds, "actual_input_tokens": length}
                for index, seconds in enumerate(timings, 1)
            )
    iids = [spec.iid for spec in cfg.engines]
    return {
        "schema": SCHEMA,
        "schema_version": 1,
        "status": "complete",
        "changed_generations": [],
        "generation_errors": [],
        "model": cfg.model,
        "contract_fingerprint": None,
        "engine_urls": {spec.iid: spec.url for spec in cfg.engines},
        "captured_at_unix": 1.7e9,
        "duration_s": 10.0,
        "process_starts": {iid: engines[iid].start for iid in iids},
        "generations": {iid: engines.digest(iid) for iid in iids},
        "input_tokens": list(lengths),
        "samples_per_group": samples,
        "groups": groups,
        "attempts": attempts,
        "candidate_deadline_s": candidate,
    }
