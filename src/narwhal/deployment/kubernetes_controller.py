"""Entry point of the controller that runs the stage graph for a NarwhalFleet."""

from __future__ import annotations

import argparse
import logging
import os
import signal
from collections.abc import Sequence
from pathlib import Path

from narwhal.runtime import kubernetes_api, kubernetes_lease
from narwhal.runtime.kubernetes_api import ApiClient
from narwhal.runtime.kubernetes_lease import KubernetesLease

from .kubernetes import objects as kubernetes_objects
from .kubernetes.controller.controller import (
    LEASE_SECONDS,
    RENEW_DEADLINE_SECONDS,
    RETRY_SECONDS,
    STATE,
    WRITE_TIMEOUT_SECONDS,
    Controller,
)
from .kubernetes.controller.fencing import fenced_client
from .kubernetes.controller.log import log
from .kubernetes.controller.settings import Settings, read_state_exports
from .spec.fleet_resource.identity import CONTROLLER_LEASE

SETTINGS = Path("/etc/narwhal/controller.json")
POD_NAME_ENV = "NARWHAL_POD_NAME"


def _exit_now(signum: int, _frame: object) -> None:
    log.info("signal %d: stopping without touching any Job", signum)
    logging.shutdown()
    os._exit(0)


def build_parser() -> argparse.ArgumentParser:
    """Argument parser of the controller."""
    parser = argparse.ArgumentParser(
        prog="python -m narwhal.deployment.kubernetes_controller",
        description="Reconcile the NarwhalFleet of the namespace by running its stage graph while "
        "this pod holds the controller Lease.",
    )
    parser.add_argument(
        "--settings",
        type=Path,
        default=SETTINGS,
        help="controller settings file, as JSON (default: %(default)s)",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=STATE,
        help="directory of the state volume (default: %(default)s)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the stage graph for the NarwhalFleet of the namespace under the controller lease."""
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    for name in ("httpx", "httpx2"):
        logging.getLogger(name).setLevel(logging.WARNING)
    settings = Settings.load(args.settings).backed_by(read_state_exports(args.state))
    holder = os.environ.get(POD_NAME_ENV, "")
    if not holder:
        parser.error(f"set {POD_NAME_ENV} to the pod's name")
    connection = kubernetes_api.in_cluster()
    lease_client = ApiClient(
        connection,
        field_manager=kubernetes_objects.MANAGER,
        backoff=kubernetes_lease.BACKOFF,
        timeout_s=RETRY_SECONDS,
    )
    lease = KubernetesLease(
        lease_client,
        CONTROLLER_LEASE,
        holder,
        LEASE_SECONDS,
        safety_margin_s=LEASE_SECONDS - RENEW_DEADLINE_SECONDS,
    )
    client = fenced_client(connection, lease, timeout_s=10.0, lost=lambda: os._exit(1))
    writer = fenced_client(
        connection, lease, timeout_s=WRITE_TIMEOUT_SECONDS, lost=lambda: os._exit(1)
    )
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, _exit_now)
    Controller(client, writer=writer, settings=settings, lease=lease, state=args.state).serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
