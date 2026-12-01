"""Run the endpoint picker in a pod: `python -m narwhal.gateway.cli`.

It reads the router Lease and the router pods through the ServiceAccount of the pod. It serves
the external processing stream of the gateway and the gRPC health service on `--grpc-port`,
and Prometheus metrics on `--metrics-port`. SIGTERM marks it not ready. It stops once the open
streams end, or after `--grace` seconds.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import math
import signal
import threading
from collections.abc import Sequence

from ..runtime import kubernetes_api as k
from ..runtime.lease import DEFAULT_SAFETY_MARGIN_S
from . import ext_proc, metrics
from .picker import Picker
from .watch import watches

log = logging.getLogger("narwhal.gateway")

FIELD_MANAGER = "narwhal-endpoint-picker"
READINESS_INTERVAL_S = 0.25


def _seconds(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(f"{text} is not a non-negative number of seconds")
    return value


def _port(text: str) -> int:
    value = int(text)
    if not 0 < value < 65536:
        raise argparse.ArgumentTypeError(f"{text} is not a TCP port")
    return value


def parser() -> argparse.ArgumentParser:
    found = argparse.ArgumentParser(
        description="Pick the router that holds the router Lease for a Gateway API "
        "Inference Extension pool"
    )
    found.add_argument("--lease", default="narwhal-router", help="the router Lease's name")
    found.add_argument(
        "--pod",
        action="append",
        required=True,
        help="a router pod's name, its --router-id, which starts its holderIdentity in the "
        "Lease; give each router",
    )
    found.add_argument("--router-port", type=_port, default=8000, help="the routers' port")
    found.add_argument("--grpc-port", type=_port, default=9002, help="the ext_proc port")
    found.add_argument("--metrics-port", type=_port, default=9090, help="the metrics port")
    found.add_argument(
        "--lease-safety-margin",
        type=_seconds,
        default=DEFAULT_SAFETY_MARGIN_S,
        help="the --lease-safety-margin of the routers. The picker stops picking a holder this "
        "many seconds, plus half a second for the renewal to reach it, before its Lease would "
        "expire unrenewed (default: %(default)s)",
    )
    found.add_argument(
        "--hold-seconds",
        type=_seconds,
        default=10.0,
        help="seconds a request waits for a ready Lease holder before its 503, as HAProxy "
        "holds one while the routers take over (default: %(default)s)",
    )
    found.add_argument(
        "--grace", type=_seconds, default=30.0, help="seconds open streams get at SIGTERM"
    )
    found.add_argument("--log-level", default="info", choices=("debug", "info", "warning"))
    return found


async def serve(picker: Picker, args: argparse.Namespace) -> None:
    health = ext_proc.Health()
    await health.start()
    grpc_server, _ = ext_proc.server(picker, health, f"[::]:{args.grpc_port}", args.hold_seconds)
    await grpc_server.start()
    metrics_server = await metrics.serve(picker, args.metrics_port)
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, stopping.set)
    log.info(
        "endpoint picker on :%d for Lease %s and pods %s",
        args.grpc_port,
        args.lease,
        ", ".join(picker.pods),
    )
    while not stopping.is_set():
        await health.update(picker.synced)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stopping.wait(), READINESS_INTERVAL_S)
    await health.update(False)
    await grpc_server.stop(args.grace)
    metrics_server.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    logging.basicConfig(
        level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    picker = Picker(args.pod, args.router_port, safety_margin_s=args.lease_safety_margin)
    connection = k.in_cluster()

    def client() -> k.ApiClient:
        return k.ApiClient(connection, field_manager=FIELD_MANAGER, timeout_s=5.0)

    stop = threading.Event()
    for watch in watches(client, picker, args.lease):
        threading.Thread(
            target=watch.run, args=(stop,), name=f"watch-{watch.name}", daemon=True
        ).start()
    try:
        asyncio.run(serve(picker, args))
    finally:
        stop.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
