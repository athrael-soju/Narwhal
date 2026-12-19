"""Fixtures for the SSH deployment tests: fleet environments, run records and fake SSH answers."""

from __future__ import annotations

import base64
import importlib
import json
import re
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from narwhal import backends, command, provenance
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.spec import release_manifest
from narwhal.deployment.ssh import trial

RUN_ID = "0123456789abcdef0123456789abcdef"
ROUTER_TOKEN = "a" * 64
ENGINE_KEY = "b" * 64
IMAGE = "ghcr.io/example/engine@sha256:" + "3" * 64


@pytest.fixture(scope="session", autouse=True)
def warm_caches() -> None:
    """Deploy command, engine backends and source digest loaded once for the session."""
    importlib.import_module("narwhal.deployment.cli")
    for name in backends.names():
        backends.load(name)
    provenance.source_digest()


@pytest.fixture
def run_id() -> str:
    """ID of the test run."""
    return RUN_ID


@pytest.fixture
def trial_file(tmp_path: Path) -> Callable[..., Any]:
    """Function that writes a valid trial file with the given fields changed."""

    def write(**fields: Any) -> Any:
        document = {
            "schema": "narwhal.capacity-trial",
            "schema_version": 1,
            "input_tokens": 512,
            "output_tokens": 64,
            "seed": 0,
            "requests": 100,
            "rates_rps": [0.5, 1.0],
            "ttft_s": 2.0,
            "tpot_s": 0.1,
            "attainment": 0.9,
            **fields,
        }
        path = tmp_path / "trial.json"
        path.write_text(json.dumps(document))
        return trial.snapshot(path)

    return write


@pytest.fixture
def known_hosts(tmp_path: Path) -> Path:
    """Known-hosts file with the key of host-a."""
    path = tmp_path / "ssh.known_hosts"
    path.write_text("host-a ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIA\n")
    return path


@pytest.fixture
def env(known_hosts: Path) -> dict[str, str]:
    """Fleet environment of two engine hosts with one router."""
    return {
        "NARWHAL_FLEET_NAME": "first-fleet",
        "NARWHAL_SSH_KNOWN_HOSTS": str(known_hosts),
        "NARWHAL_SSH_HOST_NAMES": json.dumps(
            {"deploy@host-a": "node-1", "deploy@host-b": "node-2", "deploy@host-c": "node-3"}
        ),
        "NARWHAL_NODE_1_SSH": "deploy@host-a",
        "NARWHAL_NODE_2_SSH": "deploy@host-b",
        "NARWHAL_NODE_1_ENGINE_PORT": "8001",
        "NARWHAL_NODE_2_ENGINE_PORT": "8002",
        "NARWHAL_NODE_1_KV_SIDE_CHANNEL_PORT": "5601",
        "NARWHAL_NODE_2_KV_SIDE_CHANNEL_PORT": "5602",
        "NARWHAL_NODE_1_ATTEST_PORT": "9001",
        "NARWHAL_NODE_2_ATTEST_PORT": "9002",
        "NARWHAL_NODE_1_UCX_TCP_PORT_RANGE": "20000-20099",
        "NARWHAL_NODE_2_UCX_TCP_PORT_RANGE": "20100-20199",
        "NARWHAL_ENGINE_IMAGE": IMAGE,
        "NARWHAL_ENGINE_MODEL_NAME": "served-model",
        "NARWHAL_MODEL_DIR": "/srv/models/served-model",
        "NARWHAL_MODEL_TREE_SHA256": "c" * 64,
        "NARWHAL_RUN_DIR": "/home/deploy/narwhal/runs",
        "NARWHAL_ROUTER_URL": "http://192.0.2.10:8000",
        "NARWHAL_ROUTER_TOKEN": ROUTER_TOKEN,
        "NARWHAL_ENGINE_KEY": ENGINE_KEY,
        "NARWHAL_ROUTER_OVERHEAD_S": "0.05",
        "NARWHAL_FIRST_TOKEN_MARGIN_S": "0.1",
        "NARWHAL_PROFILE_PREFILL_LENS": "1024,4096",
        "NARWHAL_PROFILE_DECODE_INPUT_LENS": "512,4096",
        "NARWHAL_PROFILE_WARMUP_REQUESTS": "2",
        "NARWHAL_CALIBRATION_INPUT_TOKENS": "256,8192",
        "NARWHAL_CALIBRATION_SAMPLES": "100",
        "NARWHAL_CALIBRATION_OBSERVATION_TIMEOUT_S": "20",
        "NARWHAL_FABRIC_PROMPT_TOKENS": "1024",
        "NARWHAL_FABRIC_HANDOFFS_PER_S": "1",
        "NARWHAL_FABRIC_BURST": "1",
        "NARWHAL_FABRIC_TRANSFER_BUDGET_S": "1",
        "NARWHAL_FABRIC_HEADROOM": "1.25",
        "NARWHAL_FABRIC_TEST_PORT": "5201",
    }


@pytest.fixture
def paired_env(env: dict[str, str]) -> dict[str, str]:
    """Fleet environment with a standby router, a load balancer and a witness."""
    return {
        **env,
        "NARWHAL_STANDBY_ROUTER_SSH": "deploy@host-c",
        "NARWHAL_STANDBY_ROUTER_URL": "http://192.0.2.12:8000",
        "NARWHAL_LOAD_BALANCER_URL": "http://192.0.2.10:8080",
        "NARWHAL_WITNESS_URL": "http://192.0.2.10:8090",
        "NARWHAL_HAPROXY_IMAGE": "sha256:" + "d" * 64,
    }


@pytest.fixture
def listing() -> Callable[[Mapping[str, str]], str]:
    """Function that encodes files as the host check script prints them."""

    def encode(files: Mapping[str, str]) -> str:
        return "".join(
            f"narwhal-file {name} {base64.b64encode(data.encode()).decode()}\n"
            for name, data in files.items()
        )

    return encode


# Files printed by the host check script on a host with Docker, no listeners and one address.
HEALTHY = {
    "info.status": "0\n",
    "info": '["name=seccomp,profile=builtin"]\n',
    "listeners": "",
    "containers": "",
    "addresses": "2: eth0    inet 192.0.2.10/24 brd 192.0.2.255 scope global eth0\n",
    "ephemeral": "32768\t60999\n",
    "reserved": "",
    "clock": "1000.5\n",
}


@pytest.fixture
def round_trip(listing: Callable[[Mapping[str, str]], str]) -> Callable[..., str]:
    """Function that encodes the files of a healthy host with the given files changed."""

    def encode(files: Mapping[str, str | None] | None = None) -> str:
        given = {**HEALTHY, **(files or {})}
        return listing({name: text for name, text in given.items() if text is not None})

    return encode


@pytest.fixture
def smi() -> Callable[..., str]:
    """Function that writes what the nvidia-smi read of a host prints: GPU rows, then a matrix."""

    def write(
        products: tuple[str, ...] = ("NVIDIA B200",) * 8,
        unlinked: tuple[tuple[int, int], ...] = (),
        matrix: str | None = None,
    ) -> str:
        rows = "".join(
            f"{n}, {name}, GPU-{n}, 00000000:{n + 1:02X}:00.0\n" for n, name in enumerate(products)
        )
        if matrix is None:
            count, cut = len(products), {frozenset(pair) for pair in unlinked}

            def mark(n: int, m: int) -> str:
                return "X" if m == n else "NS" if frozenset((n, m)) in cut else "OK"

            header = " \t" + "\t".join(f"GPU{m}" for m in range(count)) + "\t\n"
            body = "".join(
                f" GPU{n}\t" + "\t".join(mark(n, m) for m in range(count)) + "\t\n"
                for n in range(count)
            )
            legend = "\nLegend:\n\n  X    = Self\n  OK   = Status Ok\n  NS   = Not supported\n"
            matrix = header + body + legend
        return f"{rows}\0{matrix}"

    return write


# More stop commands than one test sends.
STOPS = 100


@pytest.fixture
def answer(fp: Any) -> Callable[..., None]:
    """Function that registers the output of the next matching ssh command."""
    # A failed host command stops the ones still running beside it. Whether one still runs
    # depends on thread timing, so a stop command must not take the answer of the next command.
    stop = ["ssh", fp.any(), fp.regex("(?s).*no command is running.*")]
    fp.register(stop, stdout="already ended\n", occurrences=STOPS)

    def register(
        stdout: str = "",
        *,
        destination: str | None = None,
        script: str | None = None,
        stderr: str = "",
        returncode: int = 0,
        occurrences: int = 1,
    ) -> None:
        command: list[Any] = ["ssh", fp.any()]
        if destination:
            command.append(destination)
        if script:
            command.append(fp.regex(f"(?s).*{re.escape(script)}.*"))
        elif destination:
            command.append(fp.any(max=1))
        fp.register(
            command, stdout=stdout, stderr=stderr, returncode=returncode, occurrences=occurrences
        )

    return register


def _entry(
    stage: str,
    instance: str = "",
    *,
    scope: str = "host",
    status: str = "passed",
    processes: list[dict[str, Any]] | None = None,
    products: dict[str, Any] | None = None,
) -> dict[str, Any]:
    failed = status not in ("passed", "running", "invalidated")
    return {
        "stage": stage,
        "scope": scope,
        "instance": instance,
        "status": status,
        "attempt": 1,
        "directory": f"stages/{stage}/{instance or 'fleet'}/attempt-1",
        "definition": "sha256:" + "0" * 64,
        "input_digests": {},
        "outputs": [],
        "live_outputs": [],
        "products": products or {},
        "processes": processes or [],
        "command": None,
        "started_at": 1.0,
        "ended_at": 2.0,
        "failure": {"message": "it failed", "recovery": "page", "context": {}} if failed else None,
        "invalidation": None,
        "jobs": [],
        "job_uids": {},
        "stale_jobs": [],
        "reasons": ["first run"],
        "observed_at": {},
        "reused": None,
    }


@pytest.fixture
def entry() -> Callable[..., dict[str, Any]]:
    """Function that builds the run record entry of a stage."""
    return _entry


@pytest.fixture
def write_record(tmp_path: Path) -> Callable[..., Path]:
    """Function that writes a run record with the given stage entries."""

    def write(
        *entries: dict[str, Any],
        directory: Path | None = None,
        target: str = "ssh",
        inputs: dict[str, Any] | None = None,
    ) -> Path:
        run = directory or tmp_path / "run"
        run.mkdir(mode=0o700, parents=True, exist_ok=True)
        run_record.write(
            run,
            {
                "run_id": RUN_ID,
                "target": target,
                "narwhal_version": "1.0.0",
                "revision": "test",
                "graph_sha256": "sha256:" + "1" * 64,
                "created_at": 1.0,
                "updated_at": 2.0,
                "lock": None,
                "stale_locks": [],
                "inputs": inputs or {},
                "until": None,
                "stages": {run_record.key(e["stage"], e["instance"]): e for e in entries},
            },
        )
        return run

    return write


FLEET = f"""\
apiVersion: narwhal-inference.com/v1alpha1
kind: NarwhalFleet
metadata:
  name: fleet
spec:
  engines:
    image: "{IMAGE}"
    model:
      name: served-model
      treeSha256: "{"c" * 64}"
  slo:
    routerOverheadS: "0.05"
  firstTokenMarginS: "0.1"
  profiling:
    prefillLens: [1024, 4096]
    decodeInputLens: [512, 4096]
    warmupRequests: 2
  calibration:
    inputTokens: [256, 8192]
    samples: 100
    observationTimeoutS: "20"
  ssh:
    knownHosts: ssh.known_hosts
    secretsFile: secrets.yaml
    hosts:
      - name: node-1
        destination: deploy@host-a
      - name: node-2
        destination: deploy@host-b
    router:
      url: "http://192.0.2.10:8000"
    runDir: /home/deploy/narwhal/runs
    modelDir: /srv/models/served-model
    monitoring:
      fleetName: first-fleet
"""


def pinned(reference: str, fill: str) -> release_manifest.Image:
    """Release image pinned to a digest of one repeated hex digit."""
    repository = reference.split("@")[0]
    digest = "sha256:" + fill * 64
    platform = release_manifest.Platform("sha256:" + "e" * 64, digest)
    return release_manifest.Image(f"{repository}@{digest}", digest, {"linux/amd64": platform})


@pytest.fixture
def manifest() -> release_manifest.Manifest:
    """Release manifest 1.0.0 with the built, upstream and vLLM engine images."""
    images = {
        name: pinned(f"ghcr.io/example/{name}", str(index))
        for index, name in enumerate(release_manifest.BUILT, start=4)
    }
    for name, reference in release_manifest.UPSTREAM.items():
        digest = reference.split("@")[1]
        platform = release_manifest.Platform(digest, digest)
        images[name] = release_manifest.Image(reference, digest, {"linux/amd64": platform})
    return release_manifest.Manifest(
        "1.0.0",
        images,
        {
            "narwhal": release_manifest.Chart(
                "oci://ghcr.io/example/narwhal:1.0.0", images["narwhal"].digest
            )
        },
        {"vllm": pinned(IMAGE, "3")},
    )


@pytest.fixture
def fleet_file(
    tmp_path: Path,
    known_hosts: Path,
    manifest: release_manifest.Manifest,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """Fleet file of the two-host fleet with its secrets and release manifest."""
    monkeypatch.chdir(tmp_path)
    data = manifest.encode()
    (tmp_path / "manifest.json").write_bytes(data)
    secrets = tmp_path / "secrets.yaml"
    secrets.write_text(f'routerToken: "{ROUTER_TOKEN}"\nengineKey: "{ENGINE_KEY}"\n')
    secrets.chmod(0o600)
    path = tmp_path / "fleet.yaml"
    pin = release_manifest.sha256(data)
    path.write_text(f'{FLEET}  release:\n    version: "1.0.0"\n    manifestSha256: "{pin}"\n')
    return path


@pytest.fixture
def deploy(capsys: pytest.CaptureFixture[str]) -> Callable[..., tuple[int, dict[str, Any]]]:
    """Function that runs narwhal deploy in JSON mode and returns its status and result."""

    def run(*argv: str) -> tuple[int, dict[str, Any]]:
        status = command.main(["deploy", *argv, "--format", "json"])
        captured = capsys.readouterr()
        # Written again so that a failing test shows what the command reported.
        sys.stderr.write(captured.err)
        return status, json.loads(captured.out.strip().splitlines()[-1])

    return run
