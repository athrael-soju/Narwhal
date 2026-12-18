"""Shared fixtures for timeouts, subprocesses, syncs, metrics, signing, builds and packages."""

from __future__ import annotations

import errno
import functools
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import threading
from collections.abc import Callable, Mapping
from importlib.metadata import version
from pathlib import Path
from typing import Any

import httpx
import pytest
from prometheus_client.parser import text_string_to_metric_families
from pytest_subprocess.fake_process import FakeProcess
from pytest_subprocess.process_dispatcher import ProcessDispatcher

from narwhal.config import EngineContract, FleetConfig
from narwhal.engines.validation import validation_pairs
from narwhal.observability.stack.start.services import PROMETHEUS_IMAGE
from narwhal.profiling.calibration import SCHEMA, candidate_deadline

SLOW_TIMEOUT_S = 30
SERIES = Path(__file__).parent / "data" / "metric_series.json"
# 64 hex digits, the shortest hex attestation key.
ATTESTATION_KEY = "5a" * 32
CONTRACT = EngineContract(
    engine_version="0.1",
    image_digest="sha256:" + "a" * 64,
    transfer_version="1",
    connector_version=1,
    model_architecture="TestForCausalLM",
    model_dtype="bfloat16",
    kv_heads=8,
    head_size=128,
    hidden_layers=32,
    attention_backend="FLASH_ATTN",
    kv_cache_dtype="auto",
    cross_layers_blocks=False,
    hybrid_kv_cache_manager=False,
    connector="nixl",
    kv_role="kv_both",
    transfer_mode="push",
    speculative_config="none",
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Give the slow timeout to each slow test that sets no timeout of its own."""
    for item in items:
        if item.get_closest_marker("slow") and not item.get_closest_marker("timeout"):
            item.add_marker(pytest.mark.timeout(SLOW_TIMEOUT_S))


# pytest-subprocess numbers fake pids from 1, and SSH cleanup may signal a command's process
# group. Large fake IDs reduce collisions with real groups; tests of signal results mock killpg.
FAKE_PIDS = 1 << 30

# pytest-subprocess 1.6.0 looks up, takes and deletes a registered answer without a lock. fp.any()
# hashes by identity, so each registration is its own key: the host thread that takes a key's last
# answer deletes the key while another host thread iterates the keys, which fails that thread's
# command with "dictionary changed size during iteration". Registration adds keys, so it takes the
# same lock. Fake PIDs can still repeat across threads, because _prepare_instance reads
# ProcessDispatcher._pid after the lock is released; no test depends on unique fake PIDs.
LOCKED_SUBPROCESS_VERSION = "1.6.0"
DISPATCH = "_ProcessDispatcher__dispatch"
REGISTRATIONS = ("register", "register_subprocess", "pass_command")
SUBPROCESS_LOCK = threading.Lock()


def _unlocked_dispatch() -> Callable[..., dict[str, Any] | None]:
    """The pytest-subprocess step that finds and takes an answer, checked against its callers."""
    installed = version("pytest-subprocess")
    if installed != LOCKED_SUBPROCESS_VERSION:
        raise RuntimeError(
            f"tests/conftest.py locks the answer dispatch of pytest-subprocess "
            f"{LOCKED_SUBPROCESS_VERSION}, but {installed} is installed. Check that {DISPATCH} "
            f"still finds, takes and deletes every answer and that FakeProcess adds answers only "
            f"in {', '.join(REGISTRATIONS)}, then set LOCKED_SUBPROCESS_VERSION"
        )
    bypass = [
        name
        for name in ("dispatch", "_call_async")
        if DISPATCH not in getattr(ProcessDispatcher, name).__func__.__code__.co_names
    ]
    if DISPATCH not in vars(ProcessDispatcher) or bypass:
        raise RuntimeError(
            f"pytest-subprocess {installed} has no {DISPATCH} for tests/conftest.py to lock, or "
            f"ProcessDispatcher.{', '.join(bypass)} takes answers without it"
        )
    return vars(ProcessDispatcher)[DISPATCH].__func__


UNLOCKED_DISPATCH = _unlocked_dispatch()


def locked_dispatch(cls: type[ProcessDispatcher], command: Any) -> dict[str, Any] | None:
    """Registered answer of a command, taken by one thread at a time."""
    with SUBPROCESS_LOCK:
        return UNLOCKED_DISPATCH(cls, command)


def locked(method: Callable[..., Any]) -> Callable[..., Any]:
    """FakeProcess method that adds answers while no thread takes one."""

    @functools.wraps(method)
    def call(*args: Any, **kwargs: Any) -> Any:
        with SUBPROCESS_LOCK:
            return method(*args, **kwargs)

    return call


@pytest.fixture
def fp(fp: FakeProcess, monkeypatch: pytest.MonkeyPatch) -> FakeProcess:
    """Fake subprocesses with large process IDs, safe to start from several threads."""
    ProcessDispatcher._pid = max(ProcessDispatcher._pid, FAKE_PIDS)
    monkeypatch.setattr(ProcessDispatcher, DISPATCH, classmethod(locked_dispatch))
    for name in REGISTRATIONS:
        monkeypatch.setattr(FakeProcess, name, locked(getattr(FakeProcess, name)))
    return fp


# A sync waits for the disk, which other processes may keep busy for seconds.
@pytest.fixture(autouse=True)
def no_disk_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disk syncs turned off for the test."""
    monkeypatch.setattr(os, "fsync", checked_sync)


def checked_sync(descriptor: Any) -> None:
    """Fsync that skips the disk but fails on an invalid descriptor as os.fsync does."""
    os.fstat(descriptor if isinstance(descriptor, int) else descriptor.fileno())


@pytest.fixture
def two_builds() -> Callable[..., None]:
    """Function that makes a router accept a next build for the engines that run it."""

    def accept(router: Any, upgraded: list[str], build: EngineContract = CONTRACT) -> None:
        router.builds.accept(build, upgraded)
        for iid in upgraded:
            router.builds.record(iid, build)
        router.sync_builds()

    return accept


@pytest.fixture
def anyio_backend() -> str:
    """Asyncio as the backend of the anyio tests."""
    return "asyncio"


def out_of_descriptors(number: int = errno.EMFILE) -> httpx.ConnectError:
    """Connect error that httpx raises when the router has no file descriptor left."""
    error = httpx.ConnectError("All connection attempts failed")
    error.__context__ = OSError(number, os.strerror(number))
    return error


def families(text: str) -> dict[str, Any]:
    """Type, help text and series label names of each family in metrics text."""
    found: dict[str, Any] = {}
    for family in text_string_to_metric_families(text):
        series: dict[str, set[str]] = {}
        for sample in family.samples:
            series.setdefault(sample.name, set()).update(sample.labels)
        found[family.name] = {
            "type": family.type,
            "help": family.documentation,
            "series": {name: sorted(labels) for name, labels in sorted(series.items())},
        }
    return found


@pytest.fixture
def metric_series() -> Callable[[str, str], tuple[dict[str, Any], dict[str, Any]]]:
    """Reader of the families in a scrape and the families recorded for a process."""

    def read(process: str, text: str) -> tuple[dict[str, Any], dict[str, Any]]:
        return families(text), json.loads(SERIES.read_text())[process]

    return read


@pytest.fixture
def attestation_key(tmp_path) -> Path:
    """File that contains the test fleet's attestation key."""
    path = tmp_path / "attestation.key"
    path.write_text(ATTESTATION_KEY + "\n")
    return path


@pytest.fixture
def earlier_signature() -> Callable[[dict[str, Any], bytes, str], str]:
    """Handoff signature as a router of the release before handoff version 3 computes it."""

    def sign(doc: dict[str, Any], body: bytes, token: str) -> str:
        head = json.dumps(["handoff", doc["epoch"], doc["holder"], doc["at"]]).encode()
        digest = hmac.new(token.encode(), head + b"\n" + body, hashlib.sha256).hexdigest()
        return f"sha256={digest}"

    return sign


@pytest.fixture
def promtool() -> Callable[..., subprocess.CompletedProcess[bytes]]:
    """Runner for promtool from the pinned Prometheus image, or from PATH without the image."""
    docker = shutil.which("docker")
    image = (
        docker is not None
        and subprocess.run(
            [docker, "image", "inspect", PROMETHEUS_IMAGE], capture_output=True, check=False
        ).returncode
        == 0
    )
    local = shutil.which("promtool")
    if not image and local is None:
        missing = f"neither the {PROMETHEUS_IMAGE} image nor a promtool is present"
        if "promtool" in os.environ.get("NARWHAL_REQUIRE_TOOLS", "").split(","):
            pytest.fail(missing)
        pytest.skip(missing)

    def run(
        *args: str, stdin: bytes | None = None, folder: Path | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        if image:
            mount = (
                ["--volume", f"{folder}:{folder}:ro", "--workdir", str(folder)] if folder else []
            )
            container = [str(docker), "run", "--rm", "--interactive", "--network", "none"]
            container += ["--user", f"{os.getuid()}:{os.getgid()}", *mount]
            command = [*container, "--entrypoint", "promtool", PROMETHEUS_IMAGE, *args]
        else:
            command = [str(local), *args]
        return subprocess.run(command, input=stdin, capture_output=True, check=False, cwd=folder)

    return run


@pytest.fixture
def distribution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], Path]:
    """Function that installs the metadata of a package on the import path."""
    site = tmp_path / "site"
    site.mkdir()
    monkeypatch.syspath_prepend(str(site))

    def install(name: str, version: str) -> Path:
        info = site / f"{name.replace('-', '_')}-{version}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
        return site

    return install


def fleet_calibration(
    cfg: FleetConfig,
    starts: Mapping[str, float],
    generations: Mapping[str, str],
    samples: int = 100,
    lengths: tuple[int, ...] = (100,),
) -> dict[str, Any]:
    """Complete calibration document of a fleet, with the process start and generation of each."""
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
        "process_starts": {iid: starts[iid] for iid in iids},
        "generations": {iid: generations[iid] for iid in iids},
        "input_tokens": list(lengths),
        "samples_per_group": samples,
        "groups": groups,
        "attempts": attempts,
        "candidate_deadline_s": candidate,
    }
