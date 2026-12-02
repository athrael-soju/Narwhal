"""`narwhal-attest`: the attestation sidecar that serves one engine's identity and evidence."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import hmac
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response

from narwhal import processes

from ..backends import DEFAULT_BACKEND
from ..backends import load as load_backend
from ..backends import names as backend_names
from ..cli_support import add_version_argument
from ..observability import restarts
from ..observability.metrics.exposition import CONTENT_TYPE
from ..observability.restarts import render_restarts
from .attestation import (
    ATTESTATION_PATH,
    ENGINE_METRICS_PATH,
    EVIDENCE_PATH,
    HCA_PATH,
    PROCESS_PATH,
    RESIDENCY_PATH,
    AttestationDocument,
    EngineIdentity,
    EngineIdentityReader,
    fetch_engine_identity,
    make_attestation,
)
from .host_process import process_clock
from .pod_identity import pod_clock, read_pod
from .residency import ResidencyIndex
from .residency_feed import ResidencyFeed
from .trust import connection_hooks

INFINIBAND = Path("/sys/class/infiniband")
BOOT_ID = processes.BOOT_ID
EVENTS_SOCKET = "events.sock"
REPLAY_SOCKET = "replay.sock"


@dataclass(frozen=True)
class HcaPort:
    """The RDMA device port that an engine sends its KV through, and the host it is on."""

    device: str
    port: int
    host: str | None = None

    @classmethod
    def parse(cls, value: str) -> HcaPort:
        match = re.fullmatch(r"([A-Za-z0-9_.-]+):([1-9][0-9]{0,2})", value)
        if match is None:
            raise ValueError(f"an HCA port is DEVICE:PORT, such as mlx5_0:1, not {value!r}")
        return cls(match[1], int(match[2]))

    def counters(self) -> dict[str, Any]:
        """Return the port's transmit counter, the host's boot ID and its name when it has one.

        A port without the counter file sets `counter_missing`.
        """
        boot_id = processes.boot_id(BOOT_ID)
        if not boot_id:
            raise ValueError(f"{BOOT_ID} is empty")
        port = INFINIBAND / self.device / "ports" / str(self.port)
        counter = port / "counters/port_xmit_data"
        reading: dict[str, Any] = {"device": self.device, "port": self.port, "boot_id": boot_id}
        if self.host is not None:
            reading["host"] = self.host
        try:
            words = counter.read_text().strip()
        except OSError as exc:
            error = f"{counter}: {exc}"
            if port.is_dir() and not (port / "counters").exists():
                # No mount can show it: the sysfs of a host-network container is its node's.
                error += (
                    f". The kernel shows port {self.port} of {self.device} here without its "
                    "counters, as it does to every network namespace but its initial one, such "
                    "as a node that runs as a container on a shared kernel; the counter exists "
                    "only on the machine itself"
                )
            if port.is_dir() and isinstance(exc, FileNotFoundError):
                reading["counter_missing"] = True
            return {**reading, "port_xmit_data": None, "counter_error": error}
        if not words.isdigit():
            return {
                **reading,
                "port_xmit_data": None,
                "counter_error": f"{counter} holds no counter value",
            }
        return {**reading, "port_xmit_data": int(words)}


def build_app(
    document: AttestationDocument,
    engine_base: str,
    bound_identity: EngineIdentity,
    *,
    timeout_s: float = 5.0,
    transport: httpx.AsyncBaseTransport | None = None,
    residency: ResidencyIndex | None = None,
    reader: EngineIdentityReader | None = None,
    process: Callable[[], float] | None = None,
    hca: HcaPort | None = None,
    supervised: Callable[[], dict[str, int]] | None = None,
    kubelet: Callable[[], dict[str, int]] | None = None,
    headers: Mapping[str, str] | None = None,
    evidence: Callable[[], dict[str, Any]] | None = None,
    metrics_path: str | None = None,
) -> FastAPI:
    """Return the sidecar app."""
    app = FastAPI(title="narwhal-engine-attestation")
    epoch = uuid4().hex
    identity_reader = reader or load_backend(DEFAULT_BACKEND).identity
    guarded = identity_reader.identity_needs_key and bool(headers)

    def changed() -> HTTPException:
        return HTTPException(
            status_code=503, detail="engine process changed; restart the attestation sidecar"
        )

    async def bound_process() -> None:
        if process is None:
            raise ValueError("an engine that guards its routes needs a process clock")
        if await asyncio.to_thread(process) != bound_identity.process_start_time_seconds:
            raise changed()

    keyed_hooks = connection_hooks(bound_process)

    async def current_identity() -> EngineIdentity:
        keyed, clock, hooks = None, process, None
        try:
            if guarded:
                await bound_process()
                start = bound_identity.process_start_time_seconds
                keyed, clock, hooks = headers, lambda: start, keyed_hooks
            current = await fetch_engine_identity(
                engine_base,
                timeout_s=timeout_s,
                transport=transport,
                headers=keyed,
                reader=identity_reader,
                process=clock,
                event_hooks=hooks,
            )
        except (httpx.HTTPError, OSError, ValueError, subprocess.SubprocessError) as exc:
            raise HTTPException(
                status_code=503, detail=f"engine identity unreadable: {exc}"
            ) from exc
        if current != bound_identity:
            raise changed()
        return current

    @app.get("/health")
    async def health() -> dict[str, str]:
        await current_identity()
        return {"status": "ok"}

    if process is not None:

        @app.get(PROCESS_PATH)
        async def process_start() -> dict[str, float]:
            try:
                return {"process_start_time_seconds": await asyncio.to_thread(process)}
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise HTTPException(
                    status_code=503, detail=f"engine process unreadable: {exc}"
                ) from exc

    @app.get("/metrics", summary="The restart counts of this sidecar and its engine pod")
    async def metrics() -> Response:
        counts = await asyncio.to_thread(supervised) if supervised is not None else {}
        pod = await asyncio.to_thread(kubelet) if kubelet is not None else None
        text = "".join(line + "\n" for line in render_restarts(counts, pod))
        return Response(content=text, media_type=CONTENT_TYPE)

    if metrics_path is not None:

        @app.get(ENGINE_METRICS_PATH, summary="The engine's metrics, read with its key")
        async def engine_metrics() -> Response:
            try:
                if guarded:
                    await bound_process()
                async with httpx.AsyncClient(
                    timeout=timeout_s,
                    transport=transport,
                    headers=headers if guarded else None,
                    event_hooks=keyed_hooks if guarded else None,
                ) as client:
                    response = await client.get(engine_base.rstrip("/") + metrics_path)
            except (httpx.HTTPError, OSError, ValueError, subprocess.SubprocessError) as exc:
                raise HTTPException(
                    status_code=503, detail=f"engine metrics unreadable: {exc}"
                ) from exc
            if response.status_code != 200:
                raise HTTPException(
                    status_code=503, detail=f"engine metrics returned HTTP {response.status_code}"
                )
            media = response.headers.get("content-type", CONTENT_TYPE)
            return Response(content=response.content, media_type=media)

    @app.get(ATTESTATION_PATH)
    async def attestation() -> dict[str, Any]:
        identity = await current_identity()
        return make_attestation(document, identity)

    if evidence is not None:
        key = next((v for k, v in (headers or {}).items() if k.lower() == "authorization"), "")

        @app.get(EVIDENCE_PATH)
        async def pod_evidence(request: Request) -> dict[str, Any]:
            sent = request.headers.get("authorization", "").encode()
            if key and not hmac.compare_digest(sent, key.encode()):
                raise HTTPException(status_code=401, detail="send the engine's API key")
            try:
                return await asyncio.to_thread(evidence)
            except (OSError, ValueError) as exc:
                raise HTTPException(status_code=503, detail=f"evidence unreadable: {exc}") from exc

    @app.get(HCA_PATH)
    async def hca_counters() -> dict[str, Any]:
        await current_identity()
        if hca is None:
            raise HTTPException(status_code=404, detail="the engine sends KV through no HCA port")
        try:
            return await asyncio.to_thread(hca.counters)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=503, detail=f"HCA port unreadable: {exc}") from exc

    def require_residency() -> ResidencyIndex:
        if residency is None:
            raise HTTPException(status_code=404, detail="engine publishes no cache events")
        return residency

    @app.get(RESIDENCY_PATH)
    async def residency_snapshot() -> dict[str, Any]:
        identity = await current_identity()
        index = require_residency()
        return {
            **index.snapshot(),
            "epoch": epoch,
            "process_start_time_seconds": identity.process_start_time_seconds,
        }

    @app.get(RESIDENCY_PATH + "/events")
    async def residency_events(after: int) -> dict[str, Any]:
        await current_identity()
        index = require_residency()
        result = index.changes_after(after)
        if result is None:
            raise HTTPException(status_code=410, detail="resynchronise from the residency snapshot")
        return {
            "epoch": epoch,
            "sequence": result.sequence,
            "block_size": result.block_size,
            "reason": result.reason,
            "changes": result.changes,
        }

    return app


def _kubelet(pod: str | None) -> Callable[[], dict[str, int]] | None:
    """Return the kubelet restart count of each container of `pod`, read from the pod status."""
    if pod is None:
        return None
    namespace, name = pod.split("/")
    return restarts.Cached(lambda: restarts.pod_restarts(read_pod(namespace, name)))


POD_WATCH_S = 1.0


def watch_process(process: Callable[[], float]) -> None:
    """Stop this sidecar once the engine process that `process` clocks has ended."""

    def watch() -> None:
        while True:
            time.sleep(POD_WATCH_S)
            try:
                process()
            except ValueError as error:
                print(f"narwhal-attest: {error}; stopping", file=sys.stderr, flush=True)
                os.kill(os.getpid(), signal.SIGTERM)
                return

    threading.Thread(target=watch, name="engine-process-watch", daemon=True).start()


def main(
    argv: list[str] | None = None,
    *,
    engine_headers: Mapping[str, str] | None = None,
    evidence: Callable[[], dict[str, Any]] | None = None,
) -> int:
    """Run the sidecar."""
    parser = argparse.ArgumentParser()
    add_version_argument(parser)
    parser.add_argument("--document", required=True, help="attestation document JSON")
    parser.add_argument("--engine-base", required=True, help="engine HTTP base URL")
    parser.add_argument(
        "--backend",
        default=DEFAULT_BACKEND,
        choices=backend_names(),
        help="engine backend (default: %(default)s)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: %(default)s)")
    parser.add_argument("--port", type=int, default=8010, help="TCP port (default: %(default)s)")
    parser.add_argument(
        "--timeout-s",
        type=float,
        default=5.0,
        help="engine identity HTTP timeout in seconds (default: %(default)s)",
    )
    parser.add_argument(
        "--engine-key-env",
        metavar="NAME",
        help="environment variable holding the engine API key, sent as a bearer token on the "
        "identity reads that need it",
    )
    parser.add_argument(
        "--kv-events",
        type=Path,
        help="directory holding the engine's cache-event sockets. It enables residency routes",
    )
    parser.add_argument("--model", help="served model name; required with --kv-events")
    parser.add_argument(
        "--hca",
        metavar="DEVICE:PORT",
        help="HCA port the engine sends KV through, even to engines on its own host. It "
        "enables the HCA counter route",
    )
    parser.add_argument(
        "--hca-host",
        help="the engine's host by name, such as its Kubernetes node. The HCA counter route "
        "reports it, so that engines whose hosts share a kernel are told apart",
    )
    process_owner = parser.add_mutually_exclusive_group()
    process_owner.add_argument(
        "--engine-container", help="engine container whose start time identifies the process"
    )
    process_owner.add_argument(
        "--engine-pid", type=int, help="engine process ID whose start time identifies the process"
    )
    process_owner.add_argument(
        "--engine-pod-container",
        help="engine container of this pod, by runtime container ID. Its first process in the "
        "shared process namespace identifies the engine. The sidecar exits once it ends",
    )
    parser.add_argument(
        "--pod",
        metavar="NAMESPACE/NAME",
        help="this engine pod, whose containers' kubelet restart counts /metrics exports",
    )
    args = parser.parse_args(argv)
    if args.pod is not None and args.pod.count("/") != 1:
        parser.error("--pod must be NAMESPACE/NAME")
    if not 0 <= args.port <= 65535:
        parser.error(f"--port must be between 0 and 65535, got {args.port}")
    if args.kv_events is not None and not args.model:
        parser.error("--kv-events requires --model")
    headers = dict(engine_headers or {})
    if engine_headers is None and args.engine_key_env is not None:
        key = os.environ.get(args.engine_key_env)
        if not key:
            parser.error(f"--engine-key-env {args.engine_key_env} is not set in the environment")
        headers = {"authorization": f"Bearer {key}"}
    hca = None
    if args.hca is not None:
        try:
            hca = HcaPort.parse(args.hca)
        except ValueError as exc:
            parser.error(f"--hca: {exc}")
    if args.hca_host is not None:
        if hca is None or not args.hca_host.strip():
            parser.error("--hca-host names the host of --hca's port")
        hca = dataclasses.replace(hca, host=args.hca_host)
    from ..cli_support import failure

    backend = load_backend(args.backend)
    process = None
    if args.engine_container is not None or args.engine_pid is not None:
        process = process_clock(container=args.engine_container, pid=args.engine_pid)
    elif args.engine_pod_container is None and not backend.identity.reports_process_start:
        parser.error(
            f"--backend {args.backend} requires --engine-container, --engine-pid or "
            "--engine-pod-container"
        )

    try:
        document = AttestationDocument.load(args.document)
    except (OSError, ValueError) as exc:
        return failure("narwhal-attest", f"load document {args.document}", exc, 2)
    try:
        if args.engine_pod_container is not None:
            process = pod_clock(args.engine_pod_container)
        identity = asyncio.run(
            fetch_engine_identity(
                args.engine_base,
                timeout_s=args.timeout_s,
                headers=headers,
                reader=backend.identity,
                process=process,
            )
        )
        if identity.version != document.contract.engine_version:
            raise ValueError(
                f"engine runs version {identity.version}, "
                f"document expects {document.contract.engine_version}"
            )
    except (OSError, ValueError, httpx.HTTPError, subprocess.SubprocessError) as exc:
        return failure("narwhal-attest", f"attest engine {args.engine_base}", exc, 1)
    residency = feed = None
    if args.kv_events is not None:
        residency = ResidencyIndex(
            args.model,
            document.contract.fingerprint(),
            min_block_tokens=backend.kv_events.min_block_tokens,
        )
        feed = ResidencyFeed(
            residency,
            f"ipc://{args.kv_events / EVENTS_SOCKET}",
            f"ipc://{args.kv_events / REPLAY_SOCKET}",
            decoder=backend.kv_events,
        )
        feed.start()
    if args.engine_pod_container is not None and process is not None:
        watch_process(process)
    try:
        uvicorn.run(
            build_app(
                document,
                args.engine_base,
                identity,
                timeout_s=args.timeout_s,
                residency=residency,
                reader=backend.identity,
                process=process,
                hca=hca,
                supervised=restarts.supervisor("sidecar"),
                kubelet=_kubelet(args.pod),
                headers=headers,
                evidence=evidence,
                metrics_path=backend.metrics.path,
            ),
            host=args.host,
            port=args.port,
        )
    finally:
        if feed is not None:
            feed.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
