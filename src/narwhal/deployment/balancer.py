"""The load balancer of an SSH router pair: `deploy/ha/haproxy.cfg` bound to the pair's origins.

The chart and `tools/measurement/takeover_check.py` render the same configuration.
"""

from __future__ import annotations

import json
import re
from importlib import resources

CONFIG = "haproxy.cfg"
CONTAINER_CONFIG = "/usr/local/etc/haproxy/haproxy.cfg"
# Lists SERVING_ROUTES. The chart renders the Gateway API HTTPRoute's matches from it, without
# the routes marked "gateway": false, which HAProxy forwards for monitoring.
ROUTES = "serving-routes.json"


def _serving_routes() -> tuple[tuple[str, str], ...]:
    document = json.loads(resources.files(__package__).joinpath(ROUTES).read_text())
    return tuple((route["method"], route["path"]) for route in document["routes"])


# The routes HAProxy forwards to the active router, on SSH hosts and in the chart. Every other one,
# including /narwhal/state and /metrics, answers 404 there.
SERVING_ROUTES = _serving_routes()


def shipped() -> str:
    return resources.files(__package__).joinpath(CONFIG).read_text()


def route_rules() -> str:
    """Return the frontend lines that refuse every request except those `SERVING_ROUTES` names.

    They match the method and the exact path, so no encoding or extra slash reaches another route.
    """
    lines = []
    methods = sorted({method for method, _ in SERVING_ROUTES})
    for method in methods:
        paths = " ".join(path for verb, path in SERVING_ROUTES if verb == method)
        lines.append(f"    acl narwhal_{method.lower()} method {method}")
        lines.append(f"    acl narwhal_{method.lower()}_routes path {paths}")
    allowed = " || ".join(f"narwhal_{m.lower()} narwhal_{m.lower()}_routes" for m in methods)
    lines.append(f"    http-request deny deny_status 404 unless {allowed}")
    return "\n".join(lines) + "\n"


def render(text: str, bind: str, routers: tuple[str, str]) -> str:
    """Return the configuration that listens on `bind` and forwards only `SERVING_ROUTES`.

    `bind` and each router are `host:port`.
    """
    for name, address in zip(("A", "B"), routers, strict=True):
        placeholder = f"ROUTER_{name}_ADDRESS:8000"
        if text.count(placeholder) != 1:
            raise ValueError(f"{CONFIG} needs one {placeholder}")
        text = text.replace(placeholder, address)
    text, binds = re.subn(
        r"(?m)^(\s*)bind :8000\n", lambda m: f"{m[1]}bind {bind}\n{route_rules()}", text
    )
    if binds != 1:
        raise ValueError(f"{CONFIG} needs one `bind :8000`")
    return text
