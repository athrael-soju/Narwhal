"""Attestation sidecar of an engine, with its process, residency, metrics and HCA routes."""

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
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client.core import Metric

from narwhal import processes

from ..backends import DEFAULT_BACKEND
from ..backends import load as load_backend
from ..backends import names as backend_names
from ..cli_support import add_version_argument
from ..observability import restarts
from ..observability.metrics.families import CONTENT_TYPE, add_metrics_route
from ..observability.restarts import render_restarts
from .attestation import (
    ATTESTATION_PATH,
    ENGINE_METRICS_PATH,
    EVIDENCE_PATH,
    HCA_PATH,
    NONCE,
    PROCESS_PATH,
    RESIDENCY_PATH,
    AttestationDocument,
    EngineIdentity,
    EngineIdentityReader,
    fetch_engine_identity,
    make_attestation,
    read_attestation_key,
    sign_attestation,
)
from .fence import (
    FENCE_HEADER,
    FENCE_PATH,
    STALE_EPOCH,
    WRITE_PATH,
    FenceGate,
    FenceMark,
    FenceRefused,
    StaleLeaseEpoch,
)
from .host_process import process_clock
from .pod_identity import pod_clock, read_pod
from .residency import ResidencyIndex
from .residency_feed import ResidencyFeed
from .residency_state import ResidencyState
from .role_switch import ROLE_SWITCH_TIMEOUT_S
from .trust import connection_hooks

INFINIBAND = Path("/sys/class/infiniband")
BOOT_ID = processes.BOOT_ID
EVENTS_SOCKET = "events.sock"
REPLAY_SOCKET = "replay.sock"


@dataclass(frozen=True)
class HcaPort:
    """HCA port that an engine sends KV through."""

    device: str
    port: int
    host: str | None = None

    @classmethod
    def parse(cls, value: str) -> HcaPort:
        """HCA port parsed from DEVICE:PORT."""
        match = re.fullmatch(r"([A-Za-z0-9_.-]+):([1-9][0-9]{0,2})", value)
        if match is None:
            raise ValueError(f"an HCA port is DEVICE:PORT, such as mlx5_0:1, not {value!r}")
        return cls(match[1], int(match[2]))

    def counters(self) -> dict[str, Any]:
        """Transmit counter reading of the port, with the error when the counter is unreadable."""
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
    signing_key: bytes,
    attestation_url: str,
    engine_url: str | None = None,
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
    fence: FenceGate | None = None,
    write_paths: Collection[str] = (),
) -> FastAPI:
    """Build the sidecar app bound to one engine process, signing for its attestation URL."""
    # FastAPI 0.142 and later mistake OpenTelemetry API 1.46's placeholder logger provider for a
    # configured one and then call get_logger with arguments that 1.46 refuses. Narwhal exports no
    # OpenTelemetry data. FastAPI releases before 0.142 keep the setting in FastAPI.extra.
    app = FastAPI(
        title="narwhal-engine-attestation",
        telemetry={"tracing": False, "metrics": False, "logs": False},
    )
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

    @app.get("/health", summary="Whether the engine is still the bound process")
    async def health() -> dict[str, str]:
        await current_identity()
        return {"status": "ok"}

    if process is not None:

        @app.get(PROCESS_PATH, summary="The start time of the engine process")
        async def process_start() -> dict[str, float]:
            try:
                return {"process_start_time_seconds": await asyncio.to_thread(process)}
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise HTTPException(
                    status_code=503, detail=f"engine process unreadable: {exc}"
                ) from exc

    async def metrics() -> Iterator[Metric]:
        counts = await asyncio.to_thread(supervised) if supervised is not None else {}
        pod = await asyncio.to_thread(kubelet) if kubelet is not None else None
        return render_restarts(counts, pod)

    add_metrics_route(app, metrics)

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

    @app.get(
        ATTESTATION_PATH,
        summary="The attestation document of the current engine identity, signed over a nonce",
    )
    async def attestation(
        nonce: str | None = Query(
            None,
            pattern=f"^{NONCE.pattern}$",
            description="Nonce of the reader, 32 to 128 lowercase hex digits. The signature "
            "covers it.",
        ),
    ) -> dict[str, Any]:
        identity = await current_identity()
        payload = make_attestation(document, identity)
        return sign_attestation(
            payload, signing_key, nonce, attestation_url, engine_url or engine_base
        )

    if evidence is not None:
        key = next((v for k, v in (headers or {}).items() if k.lower() == "authorization"), "")

        @app.get(EVIDENCE_PATH, summary="The pod evidence of a Kubernetes engine pod")
        async def pod_evidence(request: Request) -> dict[str, Any]:
            sent = request.headers.get("authorization", "").encode()
            if key and not hmac.compare_digest(sent, key.encode()):
                raise HTTPException(status_code=401, detail="send the engine's API key")
            try:
                return await asyncio.to_thread(evidence)
            except (OSError, ValueError) as exc:
                raise HTTPException(status_code=503, detail=f"evidence unreadable: {exc}") from exc

    if fence is not None:
        add_fence_routes(
            app,
            fence,
            engine_base,
            write_paths,
            headers=headers or {},
            hooks=keyed_hooks if process is not None else None,
            check=bound_process if process is not None else None,
            timeout_s=timeout_s,
            transport=transport,
        )

    @app.get(HCA_PATH, summary="The transmit counter of the engine's HCA port")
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

    @app.get(RESIDENCY_PATH, summary="The prefix blocks resident in the engine cache")
    async def residency_snapshot() -> dict[str, Any]:
        identity = await current_identity()
        index = require_residency()
        return {
            **index.snapshot(),
            "epoch": epoch,
            "process_start_time_seconds": identity.process_start_time_seconds,
        }

    @app.get(RESIDENCY_PATH + "/events", summary="The cache changes after a sequence number")
    async def residency_events(after: int) -> dict[str, Any]:
        await current_identity()
        index = require_residency()
        result = index.changes_after(after)
        if result is None:
            raise HTTPException(status_code=410, detail="resynchronize from the residency snapshot")
        return {
            "epoch": epoch,
            "sequence": result.sequence,
            "block_size": result.block_size,
            "reason": result.reason,
            "changes": result.changes,
        }

    return app


FENCE_BODY_BYTES = 64 * 1024


def add_fence_routes(
    app: FastAPI,
    fence: FenceGate,
    engine_base: str,
    write_paths: Collection[str],
    *,
    headers: Mapping[str, str],
    hooks: dict[str, list[Callable[[httpx.Request], Awaitable[None]]]] | None,
    check: Callable[[], Awaitable[None]] | None,
    timeout_s: float,
    transport: httpx.AsyncBaseTransport | None,
) -> None:
    """Add the routes that raise the lease-epoch fence and relay the router's fenced writes."""
    allowed = frozenset(write_paths)
    # One router request at a time: a write admitted under an older epoch reaches the engine
    # before the fence responds to a newer one.
    ordered = asyncio.Lock()

    def answer(status: int, content: dict[str, Any]) -> JSONResponse:
        return JSONResponse(content, status, headers={FENCE_HEADER: str(fence.mark.epoch)})

    async def refused(request: Request, target: str) -> JSONResponse | None:
        length = request.headers.get("content-length", "")
        if not length.isdecimal() or int(length) > FENCE_BODY_BYTES:
            detail = f"a fenced request carries a body of at most {FENCE_BODY_BYTES} bytes"
            return answer(413, {"detail": detail})
        try:
            fence.check(target, request.headers, await request.body())
        except StaleLeaseEpoch as exc:
            return answer(
                409,
                {
                    "detail": "stale lease epoch",
                    "code": STALE_EPOCH,
                    "epoch": exc.fence,
                },
            )
        except FenceRefused as exc:
            return answer(exc.status, {"detail": exc.detail})
        except OSError:
            return answer(503, {"detail": "lease fence is temporarily unavailable"})
        return None

    @app.post(FENCE_PATH, summary="Raise the lease-epoch fence to the epoch of a router write")
    async def raise_fence(request: Request) -> JSONResponse:
        async with ordered:
            return await refused(request, FENCE_PATH) or answer(200, {"epoch": fence.mark.epoch})

    @app.post(
        WRITE_PATH + "/{path:path}",
        summary="Send a router write to the engine once its lease epoch passes the fence",
    )
    async def engine_write(request: Request) -> Response:
        target = "/" + str(request.path_params["path"])
        query = request.url.query
        signed = target + (f"?{query}" if query else "")
        if target not in allowed:
            return answer(403, {"detail": f"the sidecar sends no write to {target}"})
        async with ordered:
            return await relay(request, signed)

    async def relay(request: Request, signed: str) -> Response:
        if (refusal := await refused(request, signed)) is not None:
            return refusal
        try:
            if check is not None:
                await check()
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(ROLE_SWITCH_TIMEOUT_S, connect=timeout_s),
                transport=transport,
                headers=dict(headers),
                event_hooks=hooks,
            ) as client:
                response = await client.post(
                    engine_base.rstrip("/") + signed,
                    content=await request.body(),
                    headers={"content-type": request.headers.get("content-type", "")},
                )
        except (httpx.HTTPError, OSError, ValueError, subprocess.SubprocessError):
            return answer(503, {"detail": "engine write failed"})
        except HTTPException as exc:
            return answer(exc.status_code, {"detail": exc.detail})
        return Response(
            response.content,
            response.status_code,
            headers={FENCE_HEADER: str(fence.mark.epoch)},
            media_type=response.headers.get("content-type"),
        )


def _kubelet(pod: str | None) -> Callable[[], dict[str, int]] | None:
    if pod is None:
        return None
    namespace, name = pod.split("/")
    return restarts.Cached(lambda: restarts.pod_restarts(read_pod(namespace, name)))


POD_WATCH_S = 1.0


def watch_process(process: Callable[[], float]) -> None:
    """Stop the sidecar when the engine process ends."""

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


def restore_residency(state: ResidencyState, index: ResidencyIndex) -> None:
    """Load the saved residency index into an empty index, and report the outcome."""
    try:
        restored = state.restore(index)
    except (OSError, ValueError) as exc:
        print(
            f"narwhal-attest: ignored the residency index in {state.path}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return
    if restored:
        print(
            f"narwhal-attest: restored the residency index at sequence {index.sequence} "
            f"from {state.path}",
            file=sys.stderr,
            flush=True,
        )


def build_parser() -> argparse.ArgumentParser:
    """Argument parser of the narwhal-attest command."""
    parser = argparse.ArgumentParser(
        description="Serve the attestation of one engine process, with its process start, cache "
        "residency, HCA counter and metrics routes."
    )
    add_version_argument(parser)
    parser.add_argument("--document", required=True, help="attestation document file")
    parser.add_argument("--engine-base", required=True, help="base URL of the engine's HTTP API")
    parser.add_argument(
        "--key-file",
        type=Path,
        required=True,
        help="file that contains the fleet's attestation key. The sidecar signs each "
        "attestation with it",
    )
    parser.add_argument(
        "--attestation-url",
        required=True,
        help="URL of this sidecar's /v1/attestation route, as configured in the routers' fleet "
        "file. Included in each signature",
    )
    parser.add_argument(
        "--engine-url",
        help="URL of the engine as configured in the routers' fleet file, when it differs from "
        "--engine-base. Included in each signature",
    )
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
        help="timeout of each HTTP request to the engine, in seconds (default: %(default)s)",
    )
    parser.add_argument(
        "--engine-key-env",
        metavar="NAME",
        help="environment variable that contains the engine API key. The sidecar sends the key "
        "as a bearer token when it reads the identity and the metrics of an engine that "
        "requires it",
    )
    parser.add_argument(
        "--kv-events",
        type=Path,
        help="directory of the engine's cache-event sockets, events.sock and replay.sock. The "
        "residency routes respond only when it is set",
    )
    parser.add_argument(
        "--model",
        help="served model name of the residency routes. Required with --kv-events",
    )
    parser.add_argument(
        "--residency-state",
        type=Path,
        metavar="FILE",
        help="file in which the sidecar saves its residency index. A sidecar that restarts beside "
        "the same engine process loads the index from it. Requires --kv-events",
    )
    parser.add_argument(
        "--hca",
        metavar="DEVICE:PORT",
        help="HCA port that the engine uses for KV transfers, such as mlx5_0:1. The HCA counter "
        "route responds only when it is set",
    )
    parser.add_argument(
        "--hca-host",
        help="name of the engine's host, such as its Kubernetes node. The HCA counter route "
        "reports it",
    )
    process_owner = parser.add_mutually_exclusive_group()
    process_owner.add_argument(
        "--engine-container",
        help="engine container whose start time identifies the engine process",
    )
    process_owner.add_argument(
        "--engine-pid",
        type=int,
        help="ID of the engine process. Its start time identifies the process",
    )
    process_owner.add_argument(
        "--engine-pod-container",
        help="runtime container ID of the engine container of this pod. The first process of "
        "the container identifies the engine, and the sidecar exits when that process ends",
    )
    parser.add_argument(
        "--pod",
        metavar="NAMESPACE/NAME",
        help="engine pod whose container restart counts are exported through /metrics",
    )
    parser.add_argument(
        "--fence-state",
        type=Path,
        metavar="FILE",
        help="file that stores the highest router lease epoch the sidecar has accepted. The fence "
        "and engine write routes respond only when it is set and the engine has an API key",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    engine_headers: Mapping[str, str] | None = None,
    evidence: Callable[[], dict[str, Any]] | None = None,
) -> int:
    """Run the attestation sidecar of one engine."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.pod is not None and args.pod.count("/") != 1:
        parser.error("--pod must be NAMESPACE/NAME")
    if not 0 <= args.port <= 65535:
        parser.error(f"--port must be between 0 and 65535, got {args.port}")
    if args.kv_events is not None and not args.model:
        parser.error("--kv-events requires --model")
    if args.residency_state is not None and args.kv_events is None:
        parser.error("--residency-state requires --kv-events")
    if urlsplit(args.attestation_url).path != ATTESTATION_PATH:
        parser.error(f"--attestation-url must name the {ATTESTATION_PATH} route")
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
    key = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
    fence = None
    if args.fence_state is not None and key.startswith("Bearer "):
        try:
            fence = FenceGate(key.removeprefix("Bearer "), FenceMark(args.fence_state))
        except ValueError as exc:
            return failure("narwhal-attest", f"load lease fence {args.fence_state}", exc, 2)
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
        signing_key = read_attestation_key(args.key_file)
    except (OSError, ValueError) as exc:
        return failure("narwhal-attest", f"read the attestation key {args.key_file}", exc, 2)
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
        state = None
        if args.residency_state is not None:
            state = ResidencyState(args.residency_state, identity)
            restore_residency(state, residency)
        feed = ResidencyFeed(
            residency,
            f"ipc://{args.kv_events / EVENTS_SOCKET}",
            f"ipc://{args.kv_events / REPLAY_SOCKET}",
            decoder=backend.kv_events,
            state=state,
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
                signing_key=signing_key,
                attestation_url=args.attestation_url,
                engine_url=args.engine_url,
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
                fence=fence,
                write_paths=backend.role_switch.write_paths,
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
