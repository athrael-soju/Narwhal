"""Command line of `narwhal-serve`, which runs a router over an engine fleet."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import inspect
import logging
import math
import socket
import sys
import time
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from uvicorn.config import STARTUP_FAILURE

from .cli_support import add_version_argument, failure
from .config import FleetConfig
from .observability.log_writer import defer_handlers
from .runtime.control_token import read_token
from .runtime.lease import (
    DEFAULT_SAFETY_MARGIN_S,
    FLAG_NAMES,
    LeaseError,
    LeaseOptions,
    RouterLease,
    new_holder,
)
from .runtime.listeners import add_listeners, check_http_bind
from .runtime.standby import MAX_HANDOFF_AGE_S
from .serving.app import create_app

server_log = logging.getLogger("uvicorn.error")
log = logging.getLogger("narwhal.server")

SHUTDOWN_DRAIN_S = 0.5
# Seconds that an idle client connection stays open after a response. A client loses a request
# that it sends as the router closes the connection, so this exceeds the idle time for which
# clients such as AIPerf reuse a connection (300 s by default) and the 600 s for which the
# shipped HAProxy keeps an idle connection to a router (`timeout server 10m`).
KEEP_ALIVE_S = 620
STARTUP_FAILED_EXIT = 1
# macOS can report an unlimited hard limit of open files, but refuses a soft limit above
# OPEN_MAX. Linux reports a finite hard limit, and refuses one above fs.nr_open.
OPEN_MAX = 10240
NR_OPEN_PATH = Path("/proc/sys/fs/nr_open")


LOG_LEVELS = {
    "critical": "CRITICAL",
    "error": "ERROR",
    "warning": "WARNING",
    "info": "INFO",
    "debug": "DEBUG",
    "trace": "DEBUG",
}


def _first_start(lease: RouterLease, args: argparse.Namespace) -> bool:
    """Whether the lease is absent, free or stale enough for this router to start as the primary."""
    try:
        record = lease.read()
    except (LeaseError, ValueError):
        return False
    if args.kubernetes_lease:
        return record is None or (record.epoch == 0 and not record.holder)
    return (
        record is None
        or not record.holder
        or time.time() - record.expires_at > args.standby_max_handoff_age
    )


def serve(argv: list[str] | None = None) -> int:
    """Run a router over the fleet named on the command line and return its exit status."""
    ap = build_parser()
    args = ap.parse_args(argv if argv is not None else sys.argv[1:])
    if not 0 <= args.port <= 65535:
        ap.error(f"--port must be between 0 and 65535, got {args.port}")
    if args.max_concurrent is not None and args.max_concurrent < 1:
        ap.error(f"--max-concurrent must be at least 1, got {args.max_concurrent}")
    if args.graceful_timeout is not None and args.graceful_timeout < 0:
        ap.error(f"--graceful-timeout cannot be negative, got {args.graceful_timeout}")
    if not (math.isfinite(args.shutdown_drain) and args.shutdown_drain >= 0):
        ap.error(f"--shutdown-drain must be finite and nonnegative, got {args.shutdown_drain}")

    _configure_logging(args.log_level)
    raise_open_file_limit()
    if (error := _port_in_use(args.port, args.host)) is not None:
        return failure("narwhal-serve", f"bind {args.host}:{args.port}", OSError(error), 1)

    try:
        cfg = FleetConfig.load(args.fleet)
    except (OSError, ValueError) as exc:
        return failure("narwhal-serve", f"load fleet {args.fleet}", exc, 2)
    if args.max_concurrent is not None and args.max_concurrent > cfg.max_connections:
        ap.error(
            f"--max-concurrent {args.max_concurrent} exceeds the fleet's "
            f"max_connections {cfg.max_connections}: admission would outrun the dispatch pool"
        )
    if args.resume:
        cfg.resume = True
    options = _lease_options(ap, args)
    router_id = args.router_id or f"{socket.gethostname()}:{args.port}"
    try:
        token = read_token()
        lease = options.build(new_holder(router_id), token)
    except (OSError, ValueError) as exc:
        return failure("narwhal-serve", f"configure router from {args.fleet}", exc, 2)
    claim_first = bool(args.first_start_primary and lease and _first_start(lease, args))
    try:
        app = create_app(
            cfg,
            max_concurrent=args.max_concurrent,
            journal_path=args.journal or None,
            standby_of=args.standby_of.rstrip("/") or None,
            claim_first=claim_first,
            standby_probe_interval_s=args.standby_probe_interval,
            standby_takeover_after=args.standby_takeover_after,
            standby_max_handoff_age_s=args.standby_max_handoff_age,
            router_id=router_id,
            lease=lease,
            lease_renew_interval_s=args.lease_renew_interval,
            control_token=token,
            deployment_status=args.deployment_status or None,
        )
    except (OSError, ValueError) as exc:
        return failure("narwhal-serve", f"configure router from {args.fleet}", exc, 2)
    return _run(app, cfg, args)


def build_parser() -> argparse.ArgumentParser:
    """Parser of narwhal-serve."""
    ap = argparse.ArgumentParser(
        description="Run a router over the engines of a router fleet file."
    )
    add_version_argument(ap)
    ap.add_argument("--fleet", required=True, help="router fleet file")
    ap.add_argument("--host", default="127.0.0.1", help="bind address (default: %(default)s)")
    ap.add_argument("--port", type=int, default=8000, help="TCP port (default: %(default)s)")
    ap.add_argument(
        "--log-level",
        default="info",
        choices=sorted(LOG_LEVELS),
        help="logging threshold (default: %(default)s)",
    )
    ap.add_argument(
        "--journal",
        default="",
        help="request journal file; the router rotates it to a .1 file at half of "
        "serving.max_journal_bytes (default: journal.jsonl beside the profiles file)",
    )
    ap.add_argument(
        "--max-concurrent",
        type=int,
        default=None,
        help="requests in flight at once (default: the fleet file's max_connections)",
    )
    ap.add_argument(
        "--graceful-timeout",
        type=int,
        default=None,
        help="whole seconds that the router waits at shutdown for in-flight requests to finish. "
        "Zero or greater "
        "(default: the fleet file's graceful_timeout_s)",
    )
    ap.add_argument(
        "--shutdown-drain",
        type=float,
        default=SHUTDOWN_DRAIN_S,
        help="seconds that a stopping router keeps serving after its readiness fails and before "
        "it stops listening. Zero or greater. Set it longer than the health-check interval of "
        "the load balancer (default: %(default)s)",
    )
    ap.add_argument(
        "--standby-of",
        default="",
        metavar="URL",
        help="URL of the primary router that this router shadows as a standby. The standby "
        "reports not ready while it follows the handoff of the primary. It attempts a takeover "
        "once the primary stops responding and the lease expires",
    )
    ap.add_argument(
        "--first-start-primary",
        action="store_true",
        help="start as the primary when the lease is absent or has never been held, or when a "
        "file or witness lease has no holder or expired more than --standby-max-handoff-age "
        "seconds ago. Start as the standby of --standby-of otherwise",
    )
    ap.add_argument(
        "--standby-probe-interval",
        type=float,
        default=None,
        help="seconds between the standby's probes of the primary. Positive (default: 0.25)",
    )
    ap.add_argument(
        "--standby-takeover-after",
        type=int,
        default=None,
        help="consecutive failed probes before the standby attempts a takeover. At least 1 "
        "(default: 4)",
    )
    ap.add_argument(
        "--standby-max-handoff-age",
        type=float,
        default=MAX_HANDOFF_AGE_S,
        help="maximum age in seconds of the handoff state the standby takes over with. Positive "
        "(default: %(default)s)",
    )
    ap.add_argument(
        "--lease-path",
        default="",
        help="lease file on storage that the primary and the standby share",
    )
    ap.add_argument(
        "--lease-witness",
        default="",
        help="marker file on the storage of --lease-path. The router reads and writes the lease "
        "only while the file exists",
    )
    ap.add_argument(
        "--kubernetes-lease",
        default="",
        metavar="NAME",
        help="name of the coordination.k8s.io Lease that elects the primary. The router reaches "
        "it in the namespace of its pod with the ServiceAccount of the pod. Excludes --lease-path "
        "and --lease-url",
    )
    ap.add_argument(
        "--lease-url",
        default="",
        metavar="URL",
        help="address of the narwhal-witness whose lease elects the primary, as "
        "http://HOST:PORT. The router signs its requests with NARWHAL_ROUTER_TOKEN. Excludes "
        "--lease-path and --kubernetes-lease",
    )
    ap.add_argument(
        "--router-id",
        default="",
        help="router name at the start of its lease holder name "
        "(default: the host name and the port, as HOST:PORT)",
    )
    ap.add_argument(
        "--lease-ttl",
        type=float,
        default=5.0,
        help="lease lifetime in seconds. It must exceed --lease-renew-interval plus "
        "--lease-safety-margin. With --kubernetes-lease it must be a whole number "
        "(default: %(default)s)",
    )
    ap.add_argument(
        "--lease-renew-interval",
        type=float,
        default=1.0,
        help="seconds between lease renewals. Positive (default: %(default)s)",
    )
    ap.add_argument(
        "--lease-safety-margin",
        type=float,
        default=DEFAULT_SAFETY_MARGIN_S,
        help="seconds before the lease expires at which its holder fences itself. Zero or "
        "greater, and positive with --kubernetes-lease or --lease-url. For a lease file, set it "
        "above the clock skew between the router hosts (default: %(default)s)",
    )
    ap.add_argument(
        "--deployment-status",
        default="",
        metavar="PATH",
        help="deployment status document whose stage states, times, fabric edges and "
        "attested engines /metrics exports. The router reads it on every scrape",
    )
    ap.add_argument(
        "--resume",
        action="store_true",
        help="restore the roles, ejections, lifecycle state and counters of the saved state "
        "handoff",
    )
    return ap


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=LOG_LEVELS[level],
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if LOG_LEVELS[level] != "DEBUG":
        for name in ("httpx", "httpx2"):
            logging.getLogger(name).setLevel(logging.WARNING)


def _open_file_targets(hard: int, unlimited: int) -> list[int]:
    """Soft limits of open files to try, highest first: the hard limit, fs.nr_open and OPEN_MAX."""
    targets = [OPEN_MAX] if hard == unlimited else [hard, OPEN_MAX]
    with contextlib.suppress(OSError, ValueError):
        targets.append(int(NR_OPEN_PATH.read_text()))
    return sorted({t for t in targets if hard == unlimited or t <= hard}, reverse=True)


def raise_open_file_limit() -> int | None:
    """Soft open-file limit after raising it toward the hard limit, or None without `resource`."""
    try:
        import resource
    except ImportError:
        return None
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    unlimited = resource.RLIM_INFINITY
    refusals: list[str] = []
    for target in _open_file_targets(hard, unlimited):
        if soft == unlimited or target <= soft:
            break
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (OSError, ValueError) as exc:
            refusals.append(f"{target}: {exc}")
            continue
        break
    if refusals:
        log.warning("the system refused open file limits of %s", "; ".join(refusals))
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    log.info(
        "open file limit: %s (hard limit %s)",
        "unlimited" if soft == resource.RLIM_INFINITY else soft,
        "unlimited" if hard == resource.RLIM_INFINITY else hard,
    )
    return soft


def _lease_options(ap: argparse.ArgumentParser, args: argparse.Namespace) -> LeaseOptions:
    """Lease options of the command line, checked together with the standby options."""
    for name in ("standby_probe_interval", "standby_max_handoff_age"):
        value = getattr(args, name)
        if value is not None and not math.isfinite(value):
            ap.error(f"--{name.replace('_', '-')} must be finite")
    if args.standby_probe_interval is not None and args.standby_probe_interval <= 0:
        ap.error("--standby-probe-interval must be positive")
    if args.standby_takeover_after is not None and args.standby_takeover_after < 1:
        ap.error("--standby-takeover-after must be at least 1")
    if args.standby_max_handoff_age <= 0:
        ap.error("--standby-max-handoff-age must be positive")
    options = LeaseOptions(
        path=args.lease_path or None,
        witness=args.lease_witness or None,
        kubernetes=args.kubernetes_lease or None,
        url=args.lease_url or None,
        ttl_s=args.lease_ttl,
        renew_interval_s=args.lease_renew_interval,
        safety_margin_s=args.lease_safety_margin,
    )
    try:
        options.check(FLAG_NAMES)
    except ValueError as exc:
        ap.error(str(exc))
    if args.standby_of and not options.shared:
        ap.error(
            "--standby-of requires --lease-path, --kubernetes-lease or --lease-url for fenced "
            "takeover"
        )
    if args.first_start_primary and not args.standby_of:
        ap.error("--first-start-primary requires --standby-of")
    return options


LOGGERS = ("", "uvicorn", "uvicorn.error", "uvicorn.access")


def _run(app: FastAPI, cfg: FleetConfig, args: argparse.Namespace) -> int:
    """Serve the app until the router stops and return its exit status."""
    config = uvicorn.Config(
        app,
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        timeout_keep_alive=KEEP_ALIVE_S,
        timeout_graceful_shutdown=int(
            args.graceful_timeout if args.graceful_timeout is not None else cfg.graceful_timeout_s
        ),
    )
    server = YieldingServer(config, drain_s=args.shutdown_drain)
    app.state.stop_server = functools.partial(setattr, server, "should_exit", True)
    # uvicorn.Config set up its loggers above. A write to a full pipe or a busy disk would
    # otherwise stall the event loop, and the saturation check would refuse requests.
    logs = defer_handlers(logging.getLogger(name) for name in LOGGERS)
    try:
        server.run()
    except SystemExit as exc:
        if exc.code != STARTUP_FAILURE:
            raise
        logs.stop()
        print(
            "narwhal-serve: start router: a startup check failed; the log above names it",
            file=sys.stderr,
        )
        return STARTUP_FAILED_EXIT
    finally:
        logs.stop()
    status = getattr(getattr(app.state, "router", None), "exit_status", 0)
    return status if isinstance(status, int) else 0


class YieldingServer(uvicorn.Server):
    """Uvicorn server that serves through a drain period and hands over control when it stops."""

    def __init__(self, config: uvicorn.Config, *, drain_s: float = SHUTDOWN_DRAIN_S) -> None:
        super().__init__(config)
        self.drain_s = drain_s

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        """Start serving with duplicated socket listeners so a busy event loop handles bursts."""
        await super().startup(sockets=sockets)

        def protocol() -> asyncio.Protocol:
            # Build the same protocol uvicorn uses. Uvicorn types http_protocol_class as a bare
            # asyncio.Protocol, so passing kwargs requires the same type ignore.
            return self.config.http_protocol_class(  # type: ignore[call-arg]
                config=self.config, server_state=self.server_state, app_state=self.lifespan.state
            )

        try:
            self.servers += await add_listeners(
                self.servers, protocol, backlog=self.config.backlog, ssl=self.config.ssl
            )
        except OSError as error:
            # Fail as uvicorn does when its own bind fails.
            server_log.error("Failed to add listeners on the router's listening socket: %s", error)
            for server in self.servers:
                server.close()
            await self.lifespan.shutdown()
            sys.exit(STARTUP_FAILURE)

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """Stop the router after the drain period and the handover of control."""
        state = getattr(self.config.app, "state", None)
        yield_control = getattr(state, "yield_control", None)
        if yield_control is None:
            await super().shutdown(sockets=sockets)
            return
        server_log.info("Shutting down")
        begin_shutdown = getattr(state, "begin_shutdown", None)
        if begin_shutdown is not None:
            begin_shutdown()
        await asyncio.sleep(self.drain_s)
        for server in self.servers:
            server.close()
        for sock in sockets or []:
            sock.close()
        for connection in list(self.server_state.connections):
            connection.shutdown()
        await asyncio.sleep(0.1)
        if inspect.isawaitable(handed := yield_control()):
            await handed
        try:
            await asyncio.wait_for(
                self._wait_tasks_to_complete(), timeout=self.config.timeout_graceful_shutdown
            )
        except TimeoutError:
            server_log.error(
                "Cancel %s running task(s), timeout graceful shutdown exceeded",
                len(self.server_state.tasks),
            )
            for task in self.server_state.tasks:
                task.cancel(msg="Task cancelled, timeout graceful shutdown exceeded")
        if not self.force_exit:
            await self.lifespan.shutdown()


def _port_in_use(port: int, host: str = "127.0.0.1") -> str | None:
    """Reason that the router cannot bind the address, or None when it can."""
    try:
        check_http_bind(host, port)
    except OSError as error:
        return str(error)
    return None


if __name__ == "__main__":
    raise SystemExit(serve())
