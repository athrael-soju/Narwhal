"""The router's control token, the bearer credential of its privileged routes.

The routes change membership, trust or lifecycle. The operator supplies it, as for the engine API
key. It holds at least 32 random bytes, written as at least 64 hex digits or 43 base64url
characters. This module needs only the standard library, so host tools import it without the
router's dependencies.
"""

from __future__ import annotations

import hmac
import os
import re
from collections.abc import Mapping

ROUTER_TOKEN_ENV = "NARWHAL_ROUTER_TOKEN"  # noqa: S105 - a variable name
HEX_DIGITS = 64
BASE64URL_CHARACTERS = 43
GENERATE = "python -c 'import secrets; print(secrets.token_hex(32))'"


# The body of every 401 a control route answers. It names the token and its setting, and holds
# nothing of the route, the token or the request.
UNAUTHENTICATED_ERROR = {
    "error": {
        "message": (
            "this control route needs the router control token: send it as "
            f"'Authorization: Bearer <token>', the value of {ROUTER_TOKEN_ENV} on the router"
        ),
        "type": "unauthenticated",
        "code": "router_token_required",
    }
}


def token_problem(token: str, name: str = ROUTER_TOKEN_ENV) -> str | None:
    """Why `token` is no control token, or None when it holds at least 32 bytes of entropy."""
    if not token:
        return f"set {name} to the router control token; generate one with {GENERATE}"
    if re.fullmatch(r"[0-9a-fA-F]+", token):
        if len(token) >= HEX_DIGITS:
            return None
    elif re.fullmatch(r"[A-Za-z0-9_-]+", token) and len(token) >= BASE64URL_CHARACTERS:
        return None
    return (
        f"{name} must hold at least 32 random bytes: {HEX_DIGITS} hex digits or "
        f"{BASE64URL_CHARACTERS} base64url characters; generate one with {GENERATE}"
    )


def read_token(env: Mapping[str, str] = os.environ, name: str = ROUTER_TOKEN_ENV) -> str:
    """Return the control token in `env[name]`.

    Raise `ValueError` without a valid one.
    """
    token = env.get(name, "")
    if problem := token_problem(token, name):
        raise ValueError(problem)
    return token


def headers(token: str) -> dict[str, str]:
    """Return the request headers that carry `token`."""
    return {"Authorization": f"Bearer {token}"}


def signature_matches(given: str | None, expected: str) -> bool:
    """Return whether the signature header value `given` equals `expected`, in constant time.

    A missing value, or one with a character outside ASCII, never matches.
    """
    if not given or not given.isascii():
        return False
    return hmac.compare_digest(given, expected)


def authorized(header: str | None, token: str) -> bool:
    """Whether an `Authorization` header value carries `token`, compared in constant time."""
    scheme, _, given = (header or "").partition(" ")
    return hmac.compare_digest(
        given.encode() if scheme.lower() == "bearer" else b"", token.encode()
    )
