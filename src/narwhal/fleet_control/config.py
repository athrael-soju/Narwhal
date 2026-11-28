"""Private control-service configuration and the bearer token it names."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .workloads import LoadConfig, read_load

DEFAULT_CONFIG = Path("config/fleet-control.local.json")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8020
DEFAULT_TOKEN_ENV = "NARWHAL_CONTROL_TOKEN"
DEFAULT_RUNS_DIR = Path("runs/fleet-control")
DEFAULT_HOOK_TIMEOUT_S = 900.0
DEFAULT_ROUTER_URL = "http://127.0.0.1:8000"
# Readmission validates the engine and its KV peers.
DEFAULT_ROUTER_TIMEOUT_S = 600.0
# The largest router journal extract copied for one session or load job.
DEFAULT_JOURNAL_MAX_BYTES = 256 * 1024 * 1024
# Minimum token length.
MIN_TOKEN_LENGTH = 32
# UID of the Narwhal Orchestrator dashboard.
DEFAULT_DASHBOARD_UID = "narwhal-router"
# Default panel time range and refresh interval.
DEFAULT_PANEL_FROM = "now-15m"
DEFAULT_PANEL_REFRESH = "5s"
_KEYS = {
    "host",
    "port",
    "token_env",
    "runs_dir",
    "fleet",
    "hooks",
    "router",
    "prometheus_url",
    "load",
    "console",
}
_HOOK_KEYS = {"argv", "timeout_s"}
_ROUTER_KEYS = {"url", "urls", "load_url", "timeout_s", "journal", "journals", "journal_max_bytes"}
_CONSOLE_KEYS = {
    "grafana_url",
    "dashboard_uid",
    "panels",
    "from",
    "refresh",
    "embed_in_grafana",
    "auto_connect",
    "trusted_hosts",
}
_DASHBOARD_UID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_RELATIVE_TIME = re.compile(r"^now(-[1-9][0-9]*[smhdwMy])?$")
_INTERVAL = re.compile(r"^[1-9][0-9]*[smhd]$")
_HOST_NAME = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


class ConfigError(ValueError):
    """Describe an operator-correctable configuration problem."""


@dataclass(frozen=True)
class Hook:
    """A deployment-specific command the service runs for one named operation."""

    name: str
    argv: tuple[str, ...]
    timeout_s: float = DEFAULT_HOOK_TIMEOUT_S


@dataclass(frozen=True)
class RouterEndpoint:
    """The Narwhal router, or each router of a pair, that the service calls."""

    # The single router, when `urls` is empty.
    url: str = DEFAULT_ROUTER_URL
    timeout_s: float = DEFAULT_ROUTER_TIMEOUT_S
    journal: Path | None = None
    journal_max_bytes: int = DEFAULT_JOURNAL_MAX_BYTES
    # The journal of each router of a pair, in place of `journal`.
    journals: tuple[Path, ...] = ()
    # The address of each router of a pair, in place of `url`.
    urls: tuple[str, ...] = ()
    # Where load jobs send their requests, such as the load balancer in front of a pair.
    load_url: str | None = None

    @property
    def journal_paths(self) -> tuple[Path, ...]:
        """Return every router journal the service copies extracts from."""
        return self.journals or (() if self.journal is None else (self.journal,))

    @property
    def routers(self) -> tuple[str, ...]:
        """Return the address of each router the service may call."""
        return self.urls or (self.url,)

    @property
    def load_target(self) -> str:
        """Return the base URL that load jobs send their requests to."""
        return self.load_url or self.routers[0]


@dataclass(frozen=True)
class ConsoleConfig:
    """Console settings."""

    grafana_url: str
    panels: tuple[int, ...] = ()
    dashboard_uid: str = DEFAULT_DASHBOARD_UID
    time_from: str = DEFAULT_PANEL_FROM
    refresh: str = DEFAULT_PANEL_REFRESH
    embed_in_grafana: bool = False
    auto_connect: bool = False
    trusted_hosts: tuple[str, ...] = ()


@dataclass(frozen=True)
class ControlConfig:
    """The control service configuration."""

    fleet: Path
    hooks: Mapping[str, Hook]
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    token_env: str = DEFAULT_TOKEN_ENV
    runs_dir: Path = DEFAULT_RUNS_DIR
    router: RouterEndpoint = RouterEndpoint()
    prometheus_url: str | None = None
    load: LoadConfig | None = None
    console: ConsoleConfig | None = None

    def hook(self, name: str) -> Hook:
        """Return the configured hook, or raise when the deployment did not name one."""
        try:
            return self.hooks[name]
        except KeyError:
            raise ConfigError(f"no {name!r} hook is configured") from None


def is_loopback(host: str) -> bool:
    """Return whether `host` names only the local machine."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def load_config(path: Path, env: Mapping[str, str]) -> ControlConfig:
    """Read and validate the private control configuration, reporting every problem."""
    try:
        raw = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: the configuration must be a JSON object")
    problems = [f"unknown key {key!r}" for key in sorted(set(raw) - _KEYS)]
    host = raw.get("host", DEFAULT_HOST)
    if not isinstance(host, str) or not is_loopback(host):
        problems.append(f"host must be a loopback address, got {host!r}")
    port = raw.get("port", DEFAULT_PORT)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        problems.append(f"port must be an integer from 1 through 65535, got {port!r}")
    token_env = raw.get("token_env", DEFAULT_TOKEN_ENV)
    if not isinstance(token_env, str) or not token_env:
        problems.append("token_env must name an environment variable")
    runs_dir = raw.get("runs_dir", str(DEFAULT_RUNS_DIR))
    if not isinstance(runs_dir, str) or not runs_dir:
        problems.append("runs_dir must be a path")
    fleet = raw.get("fleet", env.get("NARWHAL_FLEET"))
    if not isinstance(fleet, str) or not fleet:
        problems.append("fleet must name the baseline fleet configuration (or set NARWHAL_FLEET)")
    elif not Path(fleet).is_absolute():
        # A relative path would resolve from wherever the service starts.
        problems.append(f"fleet must be an absolute path, got {fleet!r}")
    hooks = _read_hooks(problems, raw.get("hooks"))
    router = _read_router(problems, raw.get("router", {}))
    prometheus = raw.get("prometheus_url")
    if prometheus is not None and (not isinstance(prometheus, str) or not _is_http_url(prometheus)):
        problems.append(f"prometheus_url must be an http or https URL, got {prometheus!r}")
    load = read_load(problems, raw["load"]) if "load" in raw else None
    if "load" in raw and len(router.routers) > 1 and router.load_url is None:
        # A load job against one router of a pair would fail at the first takeover.
        problems.append("router.load_url must name the load balancer of the router pair")
    console = read_console(problems, raw["console"]) if "console" in raw else None
    if problems:
        raise ConfigError(f"{path}: " + "; ".join(problems))
    return ControlConfig(
        fleet=Path(str(fleet)),
        hooks=hooks,
        host=str(host),
        port=int(port),
        token_env=str(token_env),
        runs_dir=Path(str(runs_dir)),
        router=router,
        prometheus_url=None if prometheus is None else str(prometheus).rstrip("/"),
        load=load,
        console=console,
    )


def _read_hooks(problems: list[str], raw: object) -> dict[str, Hook]:
    if not isinstance(raw, dict):
        problems.append("hooks must be an object")
        return {}
    hooks = {}
    for name, spec in raw.items():
        label = f"hooks.{name}"
        if not isinstance(spec, dict):
            problems.append(f"{label} must be an object")
            continue
        problems.extend(f"unknown key {label}.{key}" for key in sorted(set(spec) - _HOOK_KEYS))
        argv = spec.get("argv")
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(part, str) and part for part in argv)
        ):
            problems.append(f"{label}.argv must be a non-empty list of strings")
            continue
        timeout = spec.get("timeout_s", DEFAULT_HOOK_TIMEOUT_S)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, int | float)
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            problems.append(f"{label}.timeout_s must be a positive number of seconds")
            continue
        hooks[name] = Hook(name, tuple(argv), float(timeout))
    return hooks


def _read_router(problems: list[str], raw: object) -> RouterEndpoint:
    if not isinstance(raw, dict):
        problems.append("router must be an object")
        return RouterEndpoint()
    problems.extend(f"unknown key router.{key}" for key in sorted(set(raw) - _ROUTER_KEYS))
    url = raw.get("url", DEFAULT_ROUTER_URL)
    if not isinstance(url, str) or not _is_http_url(url):
        problems.append(f"router.url must be an http or https URL, got {url!r}")
    urls = raw.get("urls", [])
    if "urls" in raw and (
        not isinstance(urls, list)
        or not urls
        or not all(isinstance(each, str) and _is_http_url(each) for each in urls)
        or len({each.rstrip("/") for each in urls}) != len(urls)
    ):
        problems.append("router.urls must list the distinct http or https URL of each router")
        urls = []
    elif urls and "url" in raw:
        problems.append("set router.url or router.urls, not both")
    load_url = raw.get("load_url")
    if load_url is not None and (not isinstance(load_url, str) or not _is_http_url(load_url)):
        problems.append(f"router.load_url must be an http or https URL, got {load_url!r}")
        load_url = None
    timeout = raw.get("timeout_s", DEFAULT_ROUTER_TIMEOUT_S)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int | float)
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        problems.append("router.timeout_s must be a positive number of seconds")
        timeout = DEFAULT_ROUTER_TIMEOUT_S
    journal = raw.get("journal")
    # The router creates the journal when it starts.
    if journal is not None and (not isinstance(journal, str) or not Path(journal).is_absolute()):
        problems.append("router.journal must be the absolute path of the router's journal file")
        journal = None
    journals = raw.get("journals", [])
    if "journals" in raw and (
        not isinstance(journals, list)
        or len(journals) < 2
        or not all(isinstance(path, str) and Path(path).is_absolute() for path in journals)
        or len({os.path.normpath(path) for path in journals}) != len(journals)
    ):
        problems.append(
            "router.journals must list the distinct absolute journal paths of two or more routers"
        )
        journals = []
    elif journals and journal is not None:
        problems.append("set router.journal or router.journals, not both")
    max_bytes = raw.get("journal_max_bytes", DEFAULT_JOURNAL_MAX_BYTES)
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        problems.append("router.journal_max_bytes must be a positive number of bytes")
        max_bytes = DEFAULT_JOURNAL_MAX_BYTES
    return RouterEndpoint(
        str(url).rstrip("/"),
        float(timeout),
        None if journal is None else Path(journal),
        max_bytes,
        tuple(Path(os.path.normpath(path)) for path in journals),
        tuple(each.rstrip("/") for each in urls),
        None if load_url is None else load_url.rstrip("/"),
    )


def read_console(problems: list[str], raw: object) -> ConsoleConfig | None:
    """Validate the `console` section, appending each problem to `problems`."""
    if not isinstance(raw, dict):
        problems.append("console must be an object")
        return None
    count = len(problems)
    problems.extend(f"unknown key console.{key}" for key in sorted(set(raw) - _CONSOLE_KEYS))
    url = raw.get("grafana_url")
    same_origin = isinstance(url, str) and url.startswith("/") and not url.startswith("//")
    if (
        not isinstance(url, str)
        or not (same_origin or _is_http_url(url))
        or any(c in url for c in "?#@")
    ):
        problems.append(
            "console.grafana_url must be a path or an http or https URL without credentials, "
            "query or fragment"
        )
    uid = raw.get("dashboard_uid", DEFAULT_DASHBOARD_UID)
    if not isinstance(uid, str) or not _DASHBOARD_UID.match(uid):
        problems.append("console.dashboard_uid must be a Grafana dashboard UID")
    panels = raw.get("panels")
    if "panels" in raw and (
        not isinstance(panels, list)
        or not panels
        or not all(isinstance(p, int) and not isinstance(p, bool) and p >= 1 for p in panels)
        or len(set(panels)) != len(panels)
    ):
        problems.append("console.panels must be a non-empty list of distinct Grafana panel IDs")
    time_from = raw.get("from", DEFAULT_PANEL_FROM)
    if not isinstance(time_from, str) or not _RELATIVE_TIME.match(time_from):
        problems.append("console.from must be a relative Grafana time such as now-15m")
    refresh = raw.get("refresh", DEFAULT_PANEL_REFRESH)
    if not isinstance(refresh, str) or not _INTERVAL.match(refresh):
        problems.append("console.refresh must be an interval such as 5s or 1m")
    embed = raw.get("embed_in_grafana", False)
    if not isinstance(embed, bool):
        problems.append("console.embed_in_grafana must be true or false")
    auto_connect = raw.get("auto_connect", False)
    if not isinstance(auto_connect, bool):
        problems.append("console.auto_connect must be true or false")
    trusted = raw.get("trusted_hosts", [])
    if not isinstance(trusted, list) or not all(
        isinstance(name, str) and _HOST_NAME.match(name) for name in trusted
    ):
        problems.append("console.trusted_hosts must be a list of host names or IPv4 addresses")
    elif trusted and auto_connect is not True:
        problems.append("console.trusted_hosts requires console.auto_connect")
    if len(problems) > count:
        return None
    return ConsoleConfig(
        grafana_url=str(url).rstrip("/"),
        panels=tuple(panels or ()),
        dashboard_uid=str(uid),
        time_from=str(time_from),
        refresh=str(refresh),
        embed_in_grafana=embed,
        auto_connect=auto_connect,
        trusted_hosts=tuple(name.lower() for name in trusted),
    )


def _is_http_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


# What the scrape token is derived for: it authorises `GET /metrics` and nothing else.
SCRAPE_CONTEXT = b"narwhal-metrics-scrape"


def scrape_token(token: str) -> str:
    """The read-only token that `GET /metrics` accepts besides the control token.

    It is `HMAC-SHA256(token, "narwhal-metrics-scrape")` in hex, so Prometheus can scrape the
    service without holding a credential that can change the fleet.
    """
    return hmac.new(token.encode(), SCRAPE_CONTEXT, hashlib.sha256).hexdigest()


def read_token(config: ControlConfig, env: Mapping[str, str] = os.environ) -> str:
    """Return the bearer token from the configured environment variable."""
    token = env.get(config.token_env, "")
    if not token:
        raise ConfigError(f"{config.token_env} must hold the control bearer token")
    if len(token) < MIN_TOKEN_LENGTH or token != token.strip():
        raise ConfigError(
            f"{config.token_env} must hold at least {MIN_TOKEN_LENGTH} characters "
            "without surrounding whitespace"
        )
    return token
