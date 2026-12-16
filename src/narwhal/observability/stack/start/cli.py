"""Command that starts the monitoring stack and waits for it to collect."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence

from narwhal.observability.stack.artifacts import stage_artifacts, tool_target
from narwhal.observability.stack.make_targets import (
    ALERTMANAGER_ENV,
    DEFAULT_FLEET,
    ENGINE_GPUS_ENV,
    FLEET_ENV,
    ROUTER_URL_ENV,
    SIDECAR_URLS_ENV,
    TARGETS_URL_ENV,
    WITNESS_URL_ENV,
    TargetContract,
    load_contract,
    router_urls,
)
from narwhal.runtime.control_token import read_token

from .listeners import check_listeners
from .readiness import DEFAULT_READY_TIMEOUT_S, HttpGet, http_get, wait_collection, wait_ready
from .services import Container, StartupError, configured_services
from .stack import ComposeStack, Stack, compose_problem

DESCRIPTION = (
    "Start the monitoring stack of one fleet with Docker Compose, then wait until its services "
    "are ready and Prometheus scrapes the targets of the fleet."
)


def start(
    env: Mapping[str, str],
    stack: Stack,
    contract: TargetContract,
    *,
    get: HttpGet = http_get,
    timeout_s: float = DEFAULT_READY_TIMEOUT_S,
    target_writer: Callable[[TargetContract, str | None, str], None] = stage_artifacts,
) -> dict[str, Container]:
    """Start the stack, wait for its services and its target collection, and report each service."""
    services = configured_services(env)
    tools = tool_target(env)
    token = read_token(env)
    stack.retire_others()
    check_listeners(services, stack)
    target_writer(contract, tools, token)
    stack.up()
    launched = wait_ready(services, stack, get=get, timeout_s=timeout_s)
    prometheus = next(service for service in services if service.name == "prometheus")
    for warning in wait_collection(prometheus, contract, token, get=get, timeout_s=timeout_s):
        print(f"warning: {warning}")
    for service in services:
        container = launched[service.name]
        print(
            f"{service.label} ready at {service.listener.url} "
            f"({container.cid[:12]}, {container.image})"
        )
    return launched


def build_parser() -> argparse.ArgumentParser:
    """Argument parser of the command that starts the monitoring stack."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "--ready-timeout",
        type=float,
        default=DEFAULT_READY_TIMEOUT_S,
        help="seconds to wait for the services to become ready, and then for Prometheus to scrape "
        "the targets (default: %(default)s)",
    )
    parser.add_argument(
        "--router-url",
        action="append",
        help="router HTTP origin that Prometheus scrapes. Repeat the option for each router of a "
        f"pair (default: {ROUTER_URL_ENV}, with commas between the origins of a pair)",
    )
    parser.add_argument(
        "--targets-url",
        default=os.environ.get(TARGETS_URL_ENV),
        help="origin that Prometheus reads the engine targets from. A router pair requires the "
        "origin of the load balancer that reaches the primary (default: "
        f"{TARGETS_URL_ENV}, else the router)",
    )
    parser.add_argument(
        "--sidecar-url",
        action="append",
        help="attestation sidecar origin that Prometheus scrapes. Repeat the option for each "
        f"engine (default: {SIDECAR_URLS_ENV}, with commas between the origins)",
    )
    parser.add_argument(
        "--witness-url",
        default=os.environ.get(WITNESS_URL_ENV) or None,
        help="narwhal-witness origin that Prometheus scrapes for the lease of a router pair "
        f"(default: {WITNESS_URL_ENV})",
    )
    parser.add_argument(
        "--engine-gpu",
        action="append",
        help="engine GPU that Prometheus scrapes from the NVIDIA Data Center GPU Manager (DCGM) "
        "exporter on its host, as "
        "IID=UUID@ORIGIN: the engine ID, the GPU UUID and the exporter's origin. Repeat the "
        "option for each GPU of each engine (default: "
        f"{ENGINE_GPUS_ENV}, with commas between the entries)",
    )
    parser.add_argument(
        "--fleet-name",
        default=os.environ.get(FLEET_ENV) or DEFAULT_FLEET,
        help=f"value of the fleet label on every scraped series (default: {FLEET_ENV}, else "
        f"{DEFAULT_FLEET})",
    )
    parser.add_argument(
        "--alertmanager-url",
        default=os.environ.get(ALERTMANAGER_ENV) or None,
        help="URL of the Alertmanager that Prometheus sends alerts to. Without it, alerts show "
        f"only in Prometheus (default: {ALERTMANAGER_ENV})",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command that starts the monitoring stack."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.ready_timeout <= 0:
        parser.error("--ready-timeout must be positive")
    routers = args.router_url or [os.environ.get(ROUTER_URL_ENV, "")]
    if not router_urls(routers):
        parser.error(f"--router-url or {ROUTER_URL_ENV} is required")
    try:
        contract = load_contract(
            routers,
            args.targets_url,
            sidecars=args.sidecar_url or [os.environ.get(SIDECAR_URLS_ENV, "")],
            fleet=args.fleet_name,
            alertmanager=args.alertmanager_url,
            witness=args.witness_url,
            gpus=args.engine_gpu or [os.environ.get(ENGINE_GPUS_ENV, "")],
        )
        if problem := compose_problem():
            raise StartupError(problem)
        stack = ComposeStack(env=os.environ, fleet=contract.fleet)
        start(os.environ, stack, contract, timeout_s=args.ready_timeout)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        print(f"observability startup failed: {detail}", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired as exc:
        command = " ".join(str(part) for part in exc.cmd)
        print(
            f"observability startup failed: command exceeded {exc.timeout:g}s: {command}",
            file=sys.stderr,
        )
        return 1
    except (StartupError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"observability startup failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
