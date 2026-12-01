"""Listener and service contracts for the observability stack."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass

GRAFANA_PORT = 3000
COMMAND_TIMEOUT_S = 10.0
# Each image is pinned by tag and registry digest, as compose.yml names it. A test keeps the two
# files and the versions in step.
PROMETHEUS_IMAGE = (
    "prom/prometheus:v3.16.0"
    "@sha256:e04987641b57704f408e31f6373ba4138ecf27cb4a165d24aabb6c38fddd0f06"
)
PROMETHEUS_VERSION = "3.16.0"
GRAFANA_IMAGE = (
    "grafana/grafana:13.3.2@sha256:81556409ba48b2b922e0adb69a2511337d8ba7578f11962eefa6149a2d815101"
)
GRAFANA_VERSION = "13.3.2"
RENDERER_IMAGE = (
    "grafana/grafana-image-renderer:v5.12.12"
    "@sha256:7ec15ea713a82d0cc16aaf1575b5416a6f8b178f475f4d1685e3322a5ce3fae3"
)


class StartupError(RuntimeError):
    """Describe an operator-correctable startup failure."""


@dataclass(frozen=True)
class Listener:
    """Configured host listener for one Compose service."""

    host: str
    port: int

    @property
    def display(self) -> str:
        """Return an unambiguous address and port."""
        host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        return f"{host}:{self.port}"

    @property
    def authority(self) -> str:
        """Return an HTTP authority reachable from the host."""
        host = self.host
        if host in {"", "0.0.0.0"}:
            host = "127.0.0.1"
        elif host in {"::", "[::]"}:
            host = "::1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{host}:{self.port}"

    @property
    def url(self) -> str:
        """Return an HTTP URL reachable from the host."""
        return f"http://{self.authority}"


@dataclass(frozen=True)
class Service:
    """Expected Compose identity and HTTP contract for one service."""

    name: str
    label: str
    listener: Listener
    image: str
    version: str


@dataclass(frozen=True)
class Container:
    """Compose container identity used during readiness polling."""

    cid: str
    image: str
    status: str
    restarting: bool
    listener: str


# A host name: labels of letters, digits and hyphens, joined by dots.
_HOST_NAME = re.compile(
    r"[A-Za-z0-9]([-A-Za-z0-9]*[A-Za-z0-9])?(\.[A-Za-z0-9]([-A-Za-z0-9]*[A-Za-z0-9])?)*"
)


def bindable(host: str) -> bool:
    """Whether `host` is an IPv4 or IPv6 address or a host name, which a listener can bind."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return _HOST_NAME.fullmatch(host) is not None
    return True


def loopback(host: str) -> bool:
    """Return whether `host` is `localhost` or a loopback IP address.

    Any other host name counts as reachable from the network.
    """
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_prometheus_listener(value: str) -> Listener:
    """Return the listener for an address:port or [address]:port value."""
    raw = value.strip()
    if raw.startswith("["):
        end = raw.find("]")
        if end < 0 or end + 1 >= len(raw) or raw[end + 1] != ":":
            raise StartupError(f"invalid Prometheus listener {value!r}")
        host, port_text = raw[1:end], raw[end + 2 :]
    else:
        host, separator, port_text = raw.rpartition(":")
        if not separator:
            raise StartupError(f"Prometheus listener requires address:port, got {value!r}")
    try:
        port = int(port_text)
    except ValueError as exc:
        raise StartupError(f"invalid Prometheus listener port in {value!r}") from exc
    if not host or not 1 <= port <= 65535:
        raise StartupError(f"invalid Prometheus listener {value!r}")
    if not bindable(host):
        raise StartupError(
            f"invalid Prometheus listener {value!r}: {host!r} is no IP address or host name"
        )
    return Listener(host, port)


# The listeners the stack takes when the fleet sets none.
DEFAULT_PROMETHEUS_LISTEN_ADDRESS = "127.0.0.1:9090"
DEFAULT_GRAFANA_BIND_ADDRESS = "127.0.0.1"


def grafana_bind_host(value: str) -> str:
    """Return the host Grafana listens on, from an address with no port.

    The address is a name, an IPv4 address, or an IPv6 address, bare or in brackets. Grafana always
    listens on `GRAFANA_PORT`, so the function refuses an address that carries a port.
    """
    raw = value.strip()
    if not raw:
        raise StartupError("NARWHAL_GRAFANA_BIND_ADDRESS requires an address")
    # One colon marks `host:port`. A bracketed address followed by `:` also carries a port. A bare
    # IPv6 address has two or more colons.
    bracketed = raw.startswith("[") and raw.endswith("]")
    if not bracketed and (raw.startswith("[") or raw.count(":") == 1):
        raise StartupError(
            f"NARWHAL_GRAFANA_BIND_ADDRESS {value!r} carries a port; give the address alone, "
            f"since Grafana always listens on port {GRAFANA_PORT}"
        )
    host = raw[1:-1] if bracketed else raw
    if not bindable(host):
        raise StartupError(
            f"NARWHAL_GRAFANA_BIND_ADDRESS {value!r} is no IP address or host name; give the "
            "address Grafana listens on"
        )
    return host


def configured_services(env: Mapping[str, str]) -> tuple[Service, Service]:
    """Build the pinned service contracts from operator-selected listeners."""
    prometheus = parse_prometheus_listener(
        env.get("NARWHAL_PROMETHEUS_LISTEN_ADDRESS", DEFAULT_PROMETHEUS_LISTEN_ADDRESS)
    )
    grafana_host = grafana_bind_host(
        env.get("NARWHAL_GRAFANA_BIND_ADDRESS", DEFAULT_GRAFANA_BIND_ADDRESS)
    )
    return (
        Service(
            "prometheus",
            "Prometheus",
            prometheus,
            PROMETHEUS_IMAGE,
            PROMETHEUS_VERSION,
        ),
        Service(
            "grafana",
            "Grafana",
            Listener(grafana_host, GRAFANA_PORT),
            GRAFANA_IMAGE,
            GRAFANA_VERSION,
        ),
    )


def configured_listener(config: Mapping[str, object], service: str) -> str:
    if service == "prometheus":
        command = config.get("Cmd")
        for value in command if isinstance(command, list) else []:
            argument = str(value)
            if argument.startswith("--web.listen-address="):
                return argument.split("=", 1)[1]
        return ""
    configured_environment = config.get("Env")
    environment = {
        key: value
        for item in (configured_environment if isinstance(configured_environment, list) else [])
        if "=" in str(item)
        for key, value in [str(item).split("=", 1)]
    }
    host = environment.get("GF_SERVER_HTTP_ADDR", "127.0.0.1")
    try:
        port = int(environment.get("GF_SERVER_HTTP_PORT", GRAFANA_PORT))
    except ValueError:
        return ""
    return Listener(host, port).display
