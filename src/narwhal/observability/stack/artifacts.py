"""Prometheus and Grafana files staged in the mount directories of the monitoring stack."""

from __future__ import annotations

import base64
import copy
import json
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from narwhal.backends import load as load_backend
from narwhal.backends import names as backend_names
from narwhal.observability.stack.make_targets import (
    TargetContract,
    metrics_authority,
    write_contract,
)
from narwhal.observability.tools import METRICS_URL_ENV as TOOL_METRICS_URL_ENV

BASE = Path(__file__).resolve().parent
STATE = Path("runs") / "observability"
MOUNTS = STATE / "mounts"
FILES = {
    "prometheus.yml": "prometheus/prometheus.yml",
    "prometheus-alerts.yml": "prometheus/prometheus-alerts.yml",
    "grafana/provisioning/dashboards/narwhal.yml": "grafana-provisioning/dashboards/narwhal.yml",
    "grafana/provisioning/datasources/prometheus.yml": (
        "grafana-provisioning/datasources/prometheus.yml"
    ),
}
NARWHAL_DASHBOARD = "grafana-dashboards/narwhal.json"
TOOL_TARGETS = "prometheus/targets/tools.json"
ROUTER_TOKEN = "prometheus/router-token"
_PLACEHOLDER = re.compile(r"<<(\w+)(?:\{([^<>]*)\})?>>")
BACKEND_BADGES = "<<backend_badges>>"


def _directory(path: Path, mode: int) -> None:
    """Create a mount directory with a mode and refuse a symlink in its place."""
    if path.is_symlink():
        raise ValueError(f"Monitoring mount directory must be a real directory: {path}")
    path.mkdir(mode=mode, parents=True, exist_ok=True)
    path.chmod(mode)


def tool_target(env: Mapping[str, str]) -> str | None:
    """Scrape target of the tool metrics URL in the environment, or None when it is unset."""
    url = env.get(TOOL_METRICS_URL_ENV, "")
    if not url:
        return None
    try:
        return metrics_authority(url)
    except ValueError as exc:
        raise ValueError(f"{TOOL_METRICS_URL_ENV}: {exc}") from None


def _placeholders(value: object) -> set[str]:
    """Names of the placeholders in a dashboard value."""
    if isinstance(value, str):
        return {match[0] for match in _PLACEHOLDER.findall(value)}
    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, list):
        return {name for item in value for name in _placeholders(item)}
    return set()


def _icon(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode()


def _backend_badges() -> dict[str, Any]:
    """Grafana value mapping from each backend name to its icon."""
    options = {name: {"text": _icon(load_backend(name).icon)} for name in backend_names()}
    return {"type": "value", "options": options}


def render_dashboard(source: Mapping[str, Any]) -> dict[str, Any]:
    """Dashboard with each series placeholder filled by the queries of every backend."""
    mappings = [load_backend(name).metrics.dashboard_series for name in backend_names()]
    series = {key for mapping in mappings for key in mapping}

    def query(name: str, selector: str) -> str:
        queries = [m[name].replace("@sel", selector) for m in mappings if name in m]
        return "(" + " or ".join(f"({q})" for q in queries) + ")"

    def fill(value: Any) -> Any:
        if value == BACKEND_BADGES:
            return _backend_badges()
        if isinstance(value, str):
            return _PLACEHOLDER.sub(
                lambda match: match[0] if match[2] is None else query(match[1], match[2]),
                value,
            )
        if isinstance(value, list):
            return [fill(item) for item in value]
        if isinstance(value, dict):
            return {key: fill(item) for key, item in value.items()}
        return value

    dashboard = copy.deepcopy(dict(source))
    spec = dashboard["spec"]
    dropped = {
        name
        for name, element in spec["elements"].items()
        if _placeholders(element) - series - {"backend_badges"}
    }
    spec["elements"] = {
        name: element for name, element in spec["elements"].items() if name not in dropped
    }
    for row in spec["layout"]["spec"]["rows"]:
        grid = row["spec"]["layout"]["spec"]
        grid["items"] = [
            item for item in grid["items"] if item["spec"]["element"]["name"] not in dropped
        ]
    rendered = fill(dashboard)
    left = _placeholders(rendered)
    if left:
        raise ValueError(f"dashboard leaves fields {', '.join(sorted(left))}")
    return cast(dict[str, Any], rendered)


# The opening brace of a PromQL selector. Grafana writes a variable as ${name} and a legend field
# as {{label}}.
_SELECTOR = re.compile(r"(?<![$\{])\{(?!\{)(\}?)")
FLEET_MATCHER = 'fleet=~"$fleet"'
FLEET_VARIABLE = {
    "kind": "QueryVariable",
    "spec": {
        "name": "fleet",
        "current": {},
        "label": "Fleet",
        "hide": "dontHide",
        "refresh": "onDashboardLoad",
        "skipUrlSync": False,
        "datasource": {"type": "prometheus", "uid": "${DS_PROMETHEUS}"},
        "query": {
            "kind": "prometheus",
            "spec": {"query": 'label_values(up{job="narwhal-router"}, fleet)', "refId": "fleet"},
        },
        "regex": "",
        "sort": "alphabeticalAsc",
        "options": [],
        "multi": False,
        "includeAll": False,
        "allowCustomValue": True,
    },
}


def scope_to_fleet(dashboard: Any) -> Any:
    """Dashboard with the fleet matcher in every query and a fleet variable."""

    def scoped(value: Any, key: str = "") -> Any:
        if isinstance(value, str) and key in ("expr", "query"):
            return _SELECTOR.sub(
                lambda match: f"{{{FLEET_MATCHER}{'}' if match[1] else ','}", value
            )
        if isinstance(value, list):
            return [scoped(item) for item in value]
        if isinstance(value, dict):
            return {name: scoped(item, name) for name, item in value.items()}
        return value

    result = scoped(dashboard)
    variables = result["spec"]["variables"]
    variables.insert(1, copy.deepcopy(FLEET_VARIABLE))
    return result


def narwhal_dashboard(source: Mapping[str, Any]) -> dict[str, Any]:
    """Shipped dashboard rendered for every backend and scoped to one fleet."""
    return cast(dict[str, Any], scope_to_fleet(render_dashboard(source)))


def _write(target: Path, data: bytes) -> None:
    """Replace a file atomically with data that every user can read."""
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            os.fchmod(output.fileno(), 0o644)
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _write_targets(target: Path, authority: str | None) -> None:
    targets = [] if authority is None else [{"targets": [authority]}]
    _write(target, (json.dumps(targets, indent=2) + "\n").encode())


def render_prometheus(text: str, contract: TargetContract) -> str:
    """Prometheus configuration with its placeholders filled from a target contract."""
    scheme, authority, path = contract.alertmanager or ("http", "", "/")
    for placeholder, value in (
        ("<<targets>>", contract.targets),
        ("<<fleet>>", json.dumps(contract.fleet)),
        ("<<alertmanager_scheme>>", scheme),
        ("<<alertmanager_path>>", json.dumps(path)),
        ("<<alertmanagers>>", json.dumps(authority) if authority else ""),
    ):
        if placeholder not in text:
            raise ValueError(f"prometheus.yml has no {placeholder} placeholder")
        text = text.replace(placeholder, value)
    return text


def stage_artifacts(
    contract: TargetContract,
    tools: str | None,
    token: str,
    root: Path = MOUNTS,
    source: Path = BASE,
) -> None:
    """Write the Prometheus and Grafana files, the token, the dashboard and the target files."""
    _directory(root, 0o700)
    for relative in (
        "prometheus",
        "prometheus/targets",
        "grafana-provisioning",
        "grafana-provisioning/dashboards",
        "grafana-provisioning/datasources",
        "grafana-dashboards",
    ):
        _directory(root / relative, 0o755)
    for origin, destination in FILES.items():
        data = (source / origin).read_bytes()
        if origin == "prometheus.yml":
            data = render_prometheus(data.decode(), contract).encode()
        _write(root / destination, data)
    shipped = json.loads((source / "grafana-narwhal.json").read_text(encoding="utf-8"))
    dashboard = narwhal_dashboard(shipped)
    _write(root / NARWHAL_DASHBOARD, (json.dumps(dashboard, indent=2) + "\n").encode())
    # Prometheus runs as another user, and the mount root is private to the stack's owner.
    _write(root / ROUTER_TOKEN, token.encode())
    _write_targets(root / TOOL_TARGETS, tools)
    write_contract(contract, root / "prometheus" / "targets")
