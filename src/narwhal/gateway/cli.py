"""Command line of the endpoint picker for the Gateway API Inference Extension."""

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
    """Argument parser of the endpoint picker."""
    found = argparse.ArgumentParser(
        description="Serve the endpoint picker that sends each request of a Gateway API Inference "
        "Extension pool to the router that holds the router Lease."
    )
    found.add_argument(
        "--lease", default="narwhal-router", help="name of the router Lease (default: %(default)s)"
    )
    found.add_argument(
        "--pod",
        action="append",
        required=True,
        help="name of a router pod, which is its --router-id and the start of its holderIdentity "
        "in the Lease. Repeat the option for each router",
    )
    found.add_argument(
        "--router-port",
        type=_port,
        default=8000,
        help="TCP port of the routers (default: %(default)s)",
    )
    found.add_argument(
        "--grpc-port",
        type=_port,
        default=9002,
        help="TCP port of the ext_proc service (default: %(default)s)",
    )
    found.add_argument(
        "--metrics-port",
        type=_port,
        default=9090,
        help="TCP port of the metrics server (default: %(default)s)",
    )
    found.add_argument(
        "--lease-safety-margin",
        type=_seconds,
        default=DEFAULT_SAFETY_MARGIN_S,
        help="--lease-safety-margin of the routers, in seconds. The picker stops picking a holder "
        "this long, plus half a second, before its Lease expires unrenewed (default: %(default)s)",
    )
    found.add_argument(
        "--hold-seconds",
        type=_seconds,
        default=10.0,
        help="seconds that a request waits for a ready Lease holder before it receives HTTP 503 "
        "(default: %(default)s)",
    )
    found.add_argument(
        "--grace",
        type=_seconds,
        default=30.0,
        help="seconds that open streams get to finish after SIGTERM or SIGINT "
        "(default: %(default)s)",
    )
    found.add_argument(
        "--log-level",
        default="info",
        choices=("debug", "info", "warning"),
        help="log level (default: %(default)s)",
    )
    return found


async def serve(picker: Picker, args: argparse.Namespace) -> None:
    """Serve ext_proc, health and metrics until SIGTERM or SIGINT."""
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
    """Run the endpoint picker."""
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
