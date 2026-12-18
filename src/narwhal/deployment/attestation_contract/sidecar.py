"""Attestation sidecar of an engine: serving its document and verifying it against the engine."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import ipaddress
import json
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
from collections.abc import Callable, Mapping
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

import httpx

from narwhal.files import digest, write_private

from ...engines.attestation import (
    EVIDENCE_PATH,
    AttestationDocument,
    attested_launch,
    fetch_engine_identity,
    verify_attestation,
)
from ...engines.attestation_server import main as attest_main
from ...engines.pod_identity import (
    ENGINE_CONTAINER,
    START_TOLERANCE_S,
    EngineNotRunning,
    PodIdentityError,
    container_status,
    read_pod,
    service_account_namespace,
)
from ..launch_engine import pod as pod_steps
from ..launch_engine.backend import engine_backend
from ..launch_engine.kubernetes import CHECKED_ANNOTATION, LAUNCH_FILES, POD_RECORDS, UID
from ..launch_engine.plan import (
    POD_ADDRESS_ENV,
    env_file_name,
    env_matches,
    launch_headers,
    read_env,
)
from . import pod_evidence as evidence_files
from .capture import PUBLISHED, REFUSED, capture, published_attempt, require_pod_evidence
from .document import attested
from .evidence import checked_plan, live_container, live_native, read_json
from .pod_engine import (
    CONTAINERS,
    IDENTITY_RECORD,
    POD_NAME_ENV,
    PodEngine,
    engine_home,
    live_pod,
    pod_path,
)

POD_POLL_S = 5.0
POD_LAUNCH = "launch"
FENCE_STATE = "lease-fence.json"
RESIDENCY_STATE = "residency-state.msgpack"


def residency_arguments(plan: dict, checked: dict, state: Path) -> list[str]:
    """Sidecar arguments for KV events, when the checked engine has prefix caching and KV events."""
    events = plan.get("kv_events")
    if events is None or not checked.get("prefix_caching") or not checked.get("kv_events"):
        return []
    model = plan["args"][plan["args"].index("--served-model-name") + 1]
    return [
        *("--kv-events", events["socket_dir"], "--model", model),
        *("--residency-state", str(state / RESIDENCY_STATE)),
    ]


def attestation_url(plan: dict) -> tuple[SplitResult, str, int]:
    """Sidecar attestation URL of the plan's engine, with its host and port."""
    role = plan.get("role", "")
    if not re.fullmatch(r"engine-[1-9][0-9]*", role):
        raise ValueError("Serving plan has an invalid engine role")
    name = f"NARWHAL_NODE_{role.split('-')[1]}_ATTESTATION_URL"
    pinned = plan.get("backend") == "kubernetes"
    url = urlsplit(plan.get("attestation_url", "") if pinned else os.environ.get(name, ""))
    if url.scheme != "http" or url.path != "/v1/attestation" or not url.hostname or not url.port:
        raise ValueError(f"{name} must name the sidecar route")
    return url, url.hostname, url.port


def require_live_process_start(run: Path, plan: dict, process_start: float) -> None:
    """Check that the engine still reports the process start captured by its attestation."""
    reader = engine_backend(plan.get("engine")).identity
    live = asyncio.run(
        fetch_engine_identity(plan["endpoint"], headers=launch_headers(run, plan), reader=reader)
    )
    if live.process_start_time_seconds != process_start:
        raise ValueError(
            f"The engine reports process start {live.process_start_time_seconds}, not the "
            f"{process_start} its attestation captured; the engine process started again, "
            "so prepare, check and start a fresh launch"
        )


def _unnamed(host: str) -> bool:
    """Whether a host is a loopback or wildcard address."""
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return host in ("localhost", "")
    return address.is_loopback or address.is_unspecified


def hca_arguments(
    run: Path, plan: dict, engine: PodEngine | None = None, host: str = ""
) -> list[str]:
    """Sidecar arguments that name the HCA of an engine sending KV over RDMA."""
    path = run / env_file_name(plan)
    if not env_matches(run, plan):
        raise ValueError(f"{path.name} differs from the serving plan; prepare a fresh launch")
    env = read_env(path)
    if plan.get("backend") == "kubernetes":
        if engine is None:
            raise ValueError("a Kubernetes engine sends KV through the HCA of its pod")
        env = engine.environment(env)
    transports = set(env.get("UCX_TLS", "").split(","))
    devices = env.get("UCX_NET_DEVICES", "").split(",")
    if (
        "rc" in transports
        and len({"cuda_copy", "rocm_copy"} & transports) == 1
        and not {"cuda", "cuda_ipc", "rocm", "rocm_ipc"} & transports
        and env.get("UCX_SHM_DEVICES") == "none"
        and len(devices) == 1
        and re.fullmatch(r"[A-Za-z0-9_.-]+:[1-9][0-9]{0,2}", devices[0])
    ):
        if engine is not None:
            return ["--hca", devices[0], "--hca-host", engine.identity.node]
        if host and not _unnamed(host):
            return ["--hca", devices[0], "--hca-host", host]
        return ["--hca", devices[0]]
    return []


def engine_ready(run: Path, plan: dict) -> bool:
    """Whether the engine answers /health."""
    try:
        with httpx.Client(timeout=5, headers=launch_headers(run, plan)) as client:
            return client.get(plan["endpoint"].rstrip("/") + "/health").status_code == 200
    except httpx.HTTPError:
        return False


def checked_pod(run: Path) -> dict:
    """Runtime check of this pod, bound to the launch plan run by the pod."""
    hooks = pod_path(pod_steps.HOOKS) / "launch.json"
    if digest(run / "launch.json") != digest(hooks):
        raise ValueError(f"{run} holds another launch plan than the {hooks} this pod runs")
    _, checked, _ = checked_plan(run)
    own = os.environ.get(pod_steps.POD_UID_ENV, "")
    if checked["pod_uid"] != own:
        raise ValueError(
            f"{run / 'checked.json'} checks pod {checked['pod_uid']}, not this pod {own}; "
            "check this pod's records in a launch directory of its own"
        )
    return checked


class _Waiting:
    """Wait between polls that prints each new reason once."""

    def __init__(self) -> None:
        self.reported = ""

    def __call__(self, reason: str) -> None:
        if reason != self.reported:
            print(f"narwhal-attest: {reason}", flush=True)
            self.reported = reason
        time.sleep(POD_POLL_S)


class EvidenceServer:
    """HTTP server for the pod evidence while the sidecar waits for the engine."""

    def __init__(
        self, host: str, port: int, pod_evidence: Path, headers: Mapping[str, str] | None
    ) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path.split("?", 1)[0] != EVIDENCE_PATH:
                    self._answer(503, {"detail": "the attestation sidecar is starting"})
                elif not evidence_files.authorized(headers, self.headers.get("Authorization")):
                    self._answer(401, {"detail": "send the engine's API key"})
                else:
                    try:
                        self._answer(200, evidence_files.document(pod_evidence))
                    except (OSError, ValueError) as error:
                        self._answer(503, {"detail": f"evidence unreadable: {error}"})

            def _answer(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=self.server.serve_forever, name="pod-evidence", daemon=True
        )

    def __enter__(self) -> EvidenceServer:
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    def stop(self) -> None:
        """Stop the server and close its socket."""
        if self.thread.is_alive():
            self.server.shutdown()
        self.server.server_close()


def await_launch(run: Path, pod_evidence: Path) -> Path:
    """Wait for the check of the pod's records and write the launch directory of the pod."""
    plan = read_json(run / "launch.json")
    require_pod_evidence(plan, pod_evidence)
    wait = _Waiting()
    name = os.environ.get(POD_NAME_ENV, "")
    reason = f"waiting for the check of pod {name}'s records in its {CHECKED_ANNOTATION}"
    while True:
        try:
            pod = read_pod(service_account_namespace(), name)
        except (OSError, ValueError) as error:
            wait(f"waiting to read pod {name}: {error}")
            continue
        checked = ((pod.get("metadata") or {}).get("annotations") or {}).get(CHECKED_ANNOTATION)
        if isinstance(checked, str) and checked:
            break
        wait(reason)
    launch = pod_evidence / POD_LAUNCH
    if launch.is_dir() and not launch.is_symlink():
        shutil.rmtree(launch)
    launch.mkdir(mode=0o700)
    for file in LAUNCH_FILES:
        write_private(launch / file, (run / file).read_text())
    write_private(launch / "checked.json", checked)
    uid = json.loads(checked).get("pod_uid")
    if isinstance(uid, str) and re.fullmatch(UID, uid):
        kept = launch / POD_RECORDS / uid
        kept.mkdir(mode=0o700, parents=True, exist_ok=True)
        for record in (pod_steps.CHECKPOINT_RECORD, pod_steps.RUNTIME_RECORD):
            text = (pod_evidence / record).read_text()
            stem = record.removesuffix(".json")
            name = f"{stem}-{hashlib.sha256(text.encode()).hexdigest()[:16]}.json"
            write_private(kept / name, text)
    return launch


def unreachable(error: PodIdentityError) -> bool:
    """Whether a pod identity error came from an API server that may answer later."""
    cause = error.__cause__
    if isinstance(cause, urllib.error.HTTPError):
        return cause.code == 429 or cause.code >= 500
    return isinstance(cause, (urllib.error.URLError, TimeoutError, ConnectionError))


def await_pod_engine(run: Path, plan: dict) -> PodEngine:
    """Wait until the engine of the pod runs and answers /health."""
    wait = _Waiting()
    while True:
        try:
            engine = live_pod(checked_pod(run))
        except EngineNotRunning as error:
            wait(f"waiting for the engine: {error}")
            continue
        except PodIdentityError as error:
            if not unreachable(error):
                raise
            wait(f"waiting to read the engine's pod: {error}")
            continue
        if engine_ready(run, plan):
            return engine
        wait(f"waiting for {plan['endpoint']} to answer /health")


def pod_attempt(run: Path, plan: dict, pod_evidence: Path) -> tuple[Path, PodEngine]:
    """Published attempt of the pod's engine, captured first when none exists."""
    engine = await_pod_engine(run, plan)
    home = engine_home(pod_evidence, engine.identity.container_id)
    if not (home / PUBLISHED).exists():
        print(
            f"narwhal-attest: capturing the attestation of engine container "
            f"{engine.identity.container_id}",
            flush=True,
        )
        try:
            capture(run, pod_evidence=pod_evidence)
        except ValueError:
            if (home / REFUSED).exists():
                hold(run, engine)
            raise
    return published_attempt(home), engine


def hold(run: Path, engine: PodEngine) -> None:
    """Wait for a new engine container after a refused attestation."""
    print(
        f"narwhal-attest: published no attestation of engine container "
        f"{engine.identity.container_id}; waiting for a new engine container",
        flush=True,
    )
    while True:
        time.sleep(POD_POLL_S)
        try:
            if live_pod(checked_pod(run)).identity.container_id != engine.identity.container_id:
                return
        except (EngineNotRunning, OSError, ValueError):
            return


def serve(run: Path, key_file: Path, pod_evidence: Path | None = None) -> int:
    """Serve the signed attestation of an engine once its document matches the current evidence."""
    plan = read_json(run / "launch.json")
    backend = engine_backend(plan.get("engine"))
    evidence: Callable[[], dict] | None = None
    if require_pod_evidence(plan, pod_evidence):
        assert pod_evidence is not None
        _, _, port = attestation_url(plan)
        early = EvidenceServer(
            os.environ.get(POD_ADDRESS_ENV, ""), port, pod_evidence, launch_headers(run, plan)
        )
        with early:
            run = await_launch(run, pod_evidence)
            attempt, engine = pod_attempt(run, plan, pod_evidence)
        evidence = functools.partial(evidence_files.document, pod_evidence)
        plan, checked, _ = checked_plan(run)
        process = ["--engine-pod-container", engine.identity.container_id]
        _, _, port = attestation_url(plan)
        host = engine.identity.pod_ip
        pod_engine: PodEngine | None = engine
        process += ["--pod", f"{engine.identity.namespace}/{engine.identity.pod}"]
    else:
        pod_engine = None
        plan, checked, _ = checked_plan(run)
        if plan.get("backend") == "native":
            process = ["--engine-pid", str(live_native(run, plan, checked)["pid"])]
        else:
            process = ["--engine-container", live_container(run, checked)]
        _, host, port = attestation_url(plan)
        attempt = published_attempt(run)
    destination = attempt / "engine-attestation.json"
    AttestationDocument.load(destination)
    document, process_start = attested(run, attempt)
    if read_json(destination) != document:
        raise ValueError("Attestation document differs from current serving evidence")
    if process_start is not None:
        require_live_process_start(run, plan, process_start)
    arguments = [
        "--document",
        str(destination),
        "--engine-base",
        plan["endpoint"],
        "--key-file",
        str(key_file),
        "--attestation-url",
        attestation_url(plan)[0].geturl(),
        "--host",
        host,
        "--port",
        str(port),
        "--backend",
        backend.name,
        "--fence-state",
        str((pod_evidence or run) / FENCE_STATE),
    ]
    if not backend.identity.reports_process_start or plan.get("backend") == "kubernetes":
        arguments += process
    return attest_main(
        arguments
        + residency_arguments(plan, checked, pod_evidence or run)
        + hca_arguments(run, plan, pod_engine, "" if pod_engine else host),
        engine_headers=launch_headers(run, plan) or {},
        evidence=evidence,
    )


def pod_verification(pod_evidence: Path, checked: dict) -> tuple[Path, dict]:
    """Evidence directory and identity record of the live engine container of the checked pod."""
    recorded = [
        read_json(published_attempt(published.parent) / IDENTITY_RECORD)
        for published in sorted((pod_evidence / CONTAINERS).glob(f"*/{PUBLISHED}"))
    ]
    pods = {(record["namespace"], record["pod"], record["pod_uid"]) for record in recorded}
    if not pods:
        raise ValueError(
            f"no engine container of pod {checked['pod_uid']} has published an attestation in "
            f"{pod_evidence / CONTAINERS}"
        )
    if len(pods) != 1 or next(iter(pods))[2] != checked["pod_uid"]:
        raise ValueError(f"{pod_evidence} holds attestations of pods other than the checked one")
    [(namespace, name, uid)] = pods
    pod = read_pod(namespace, name)
    if pod.get("metadata", {}).get("uid") != uid:
        raise ValueError(f"pod {namespace}/{name} is no longer the checked pod {uid}")
    live = container_status(pod, ENGINE_CONTAINER)
    home = engine_home(pod_evidence, live["container_id"])
    if not (home / PUBLISHED).exists():
        raise ValueError(
            f"engine container {live['container_id']} of pod {namespace}/{name} has published "
            "no attestation; its sidecar captures one once the engine answers /health"
        )
    record = read_json(published_attempt(home) / IDENTITY_RECORD)
    for field in ("container_id", "image_id", "started_at"):
        if live[field] != record[field]:
            raise ValueError(
                f"the engine container's {field} is {live[field]}, not the {record[field]} its "
                "attestation binds"
            )
    return home, record


def verify(run: Path, pod_evidence: Path | None = None, into: Path | None = None) -> Path:
    """Check the running sidecar against the live engine and return the directory of the check."""
    plan = read_json(run / "launch.json")
    recorded = None
    if require_pod_evidence(plan, pod_evidence):
        assert pod_evidence is not None
        _, checked, _ = checked_plan(run)
        home, recorded = pod_verification(pod_evidence, checked)
    else:
        home = run
    document = AttestationDocument.load(published_attempt(home) / "engine-attestation.json")
    url, _, _ = attestation_url(plan)
    route = url.geturl()
    base = f"{url.scheme}://{url.netloc}"
    out = Path(tempfile.mkdtemp(prefix="attestation-check-", dir=into or home))
    responses = {}
    with httpx.Client(timeout=15) as client:
        for name, path in (("health", "/health"), ("attestation", "/v1/attestation")):
            response = client.get(base + path)
            write_private(out / f"{name}.json", response.text)
            write_private(out / f"{name}.status", f"{response.status_code}\n")
            responses[name] = response
    for name, response in responses.items():
        if response.status_code != 200:
            raise ValueError(f"Sidecar {name} returned HTTP {response.status_code}; inspect {out}")
    reader = engine_backend(plan.get("engine")).identity
    headers = launch_headers(run, plan)
    if reader.reports_process_start:
        live = fetch_engine_identity(plan["endpoint"], headers=headers)
    else:
        live = fetch_engine_identity(
            plan["endpoint"], headers=headers, reader=reader, attestation_url=route
        )
    identity = asyncio.run(live)
    write_private(out / "identity.json", json.dumps(asdict(identity), indent=2) + "\n")
    payload = responses["attestation"].json()
    failures = verify_attestation(payload, document.contract, identity)
    if recorded is not None:
        failures += pod_failures(payload, recorded)
    if failures:
        raise ValueError(
            "Sidecar attestation fails against the live engine: " + "; ".join(failures)
        )
    return out


def pod_failures(payload: dict, recorded: dict) -> list[str]:
    """Mismatches between the attestation of a sidecar and the recorded engine container."""
    failures = []
    launch = attested_launch(payload)
    if launch.get("image_id") != recorded["image_id"]:
        failures.append(
            f"launch.image_id is {launch.get('image_id')!r}, the engine container runs "
            f"{recorded['image_id']!r}"
        )
    engine = payload.get("engine")
    started = engine.get("process_start_time_seconds") if isinstance(engine, dict) else None
    if (
        not isinstance(started, int | float)
        or isinstance(started, bool)
        or abs(started - recorded["process_start_time_seconds"]) > START_TOLERANCE_S
    ):
        failures.append(
            f"engine process started at {started}, not with engine container "
            f"{recorded['container_id']} at {recorded['process_start_time_seconds']}"
        )
    return failures
