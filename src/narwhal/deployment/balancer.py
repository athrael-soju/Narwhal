"""HAProxy configuration of the load balancer in front of the router pair."""

from __future__ import annotations

import json
import re
from importlib import resources

CONFIG = "haproxy.cfg"
CONTAINER_CONFIG = "/usr/local/etc/haproxy/haproxy.cfg"
CONTAINER_CERTIFICATE = "/usr/local/etc/haproxy/tls.pem"
ROUTES = "serving-routes.json"
# Without it, a bind accepts HTTP/2: through ALPN over TLS, or from a connection that opens
# with the HTTP/2 preface.
HTTP1 = "proto h1"


def _routes() -> list[dict]:
    return json.loads(resources.files(__package__).joinpath(ROUTES).read_text())["routes"]


SERVING_ROUTES = tuple((route["method"], route["path"]) for route in _routes())
PRIVATE_ROUTES = tuple(route["path"] for route in _routes() if not route.get("gateway", True))


def shipped() -> str:
    """HAProxy configuration shipped with the package."""
    return resources.files(__package__).joinpath(CONFIG).read_text()


def route_rules() -> str:
    """HAProxy rules that deny every request outside the serving routes."""
    lines = []
    methods = sorted({method for method, _ in SERVING_ROUTES})
    for method in methods:
        paths = " ".join(path for verb, path in SERVING_ROUTES if verb == method)
        lines.append(f"    acl narwhal_{method.lower()} method {method}")
        lines.append(f"    acl narwhal_{method.lower()}_routes path {paths}")
    allowed = " || ".join(f"narwhal_{m.lower()} narwhal_{m.lower()}_routes" for m in methods)
    lines.append(f"    http-request deny deny_status 404 unless {allowed}")
    return "\n".join(lines) + "\n"


def render(text: str, bind: str, routers: tuple[str, str], tls_bind: str = "") -> str:
    """HAProxy configuration with the bind addresses, router addresses and route rules filled in.

    Every listener accepts HTTP/1 only. A TLS bind address adds a listener that serves the
    certificate at CONTAINER_CERTIFICATE and denies the routes that a Gateway does not forward.
    """
    for name, address in zip(("A", "B"), routers, strict=True):
        placeholder = f"ROUTER_{name}_ADDRESS:8000"
        if text.count(placeholder) != 1:
            raise ValueError(f"{CONFIG} needs one {placeholder}")
        text = text.replace(placeholder, address)
    tls = (
        f"    bind {tls_bind} ssl crt {CONTAINER_CERTIFICATE} ssl-min-ver TLSv1.2 "
        f"alpn http/1.1 {HTTP1}\n"
        if tls_bind
        else ""
    )
    private = ""
    if tls_bind and PRIVATE_ROUTES:
        paths = " ".join(PRIVATE_ROUTES)
        private = f"    http-request deny deny_status 404 if {{ ssl_fc }} {{ path {paths} }}\n"
    text, binds = re.subn(
        r"(?m)^(\s*)bind :8000\n",
        lambda m: f"{m[1]}bind {bind} {HTTP1}\n{tls}{route_rules()}{private}",
        text,
    )
    if binds != 1:
        raise ValueError(f"{CONFIG} needs one `bind :8000`")
    return text
