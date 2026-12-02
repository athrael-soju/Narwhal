"""Credential redaction for command results, diagnostic bundles and deploy messages."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

REDACTED = "[REDACTED]"

_CREDENTIAL_NAME = re.compile(r"KEY|TOKEN|PASSWORD|PASSWD|SECRET|CREDENTIAL|AUTHORIZATION", re.I)
_CREDENTIAL_WORD = (
    r"(?:password[s]?|passwd|secret|token|api[_-]?key|authorization|private[_-]?key|"
    r"credential[s]?|access[_-]?key|engine[_-]?key)"
)
# Field names are matched in snake case, so `engineKey` reads as `engine_key`.
_CREDENTIAL_FIELD = re.compile(rf"(?:^|[_-]){_CREDENTIAL_WORD}$", re.I)
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_URL_CREDENTIALS = re.compile(r"(?i)(https?://)[^/@\s]+@")
_BEARER = re.compile(r"(?i)\b(bearer\s+)[^\s\"']+")
# A basic value follows an authorization label or a capitalised `Basic`, so prose keeps "basic".
_BASIC = re.compile(
    r"(?i:(\bauthorization[\"']?\s*[:=,]\s*[\"']?basic\s+))[^\s\"']+"
    r"|(\b(?:Basic|BASIC)[ \t]+)[^\s\"']+"
)
_QUERY = re.compile(r"(?i)([?&](?:api[_-]?key|token|password|secret|credential)=)[^&\s\"']+")
# A name ending in a credential word, in any case and with or without a separator, then `=`
# and a value. A plural such as `max_tokens` is no credential name.
_ASSIGNED = re.compile(
    r"(?i)(?<![\w-])([\w-]*?(?:key|token|passwords?|passwd|secret|credentials?|authorization)=)"
    r"((?:\"(?:[^\"\\]|\\.)*\"|'[^']*'|[^\s\"']|[\"'])+)"
)
_QUOTED = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'")
_NUMBER = re.compile(r"\d+\.\d+")
_CLOSING = re.compile(r"[)\]},;]*")
# A secret this short also appears inside ordinary words, so only a whole word is one.
_SHORT = 4


def credential_name(name: str) -> bool:
    """Return whether an environment variable's name says it holds a credential."""
    return bool(_CREDENTIAL_NAME.search(name))


def credential_field(name: str) -> bool:
    """Return whether a field or argument name holds a credential, in any of its spellings."""
    return bool(_CREDENTIAL_FIELD.search(_CAMEL_BOUNDARY.sub("_", name)))


def _assigned(match: re.Match[str]) -> str:
    value = match[2]
    if _NUMBER.fullmatch(value):
        # A ratio such as `chars_per_token=3.8`; a credential field keeps a float too.
        return match[0]
    quoted = _QUOTED.match(value)
    if quoted and _CLOSING.fullmatch(value[quoted.end() :]):
        # A quoted value ends at its quote, before the brackets or commas that close it.
        return f"{match[1]}{value[0]}{REDACTED}{value[0]}{value[quoted.end() :]}"
    return match[1] + REDACTED


def _basic(match: re.Match[str]) -> str:
    return (match[1] or match[2]) + REDACTED


class Redactor:
    """Replace credentials with `[REDACTED]`.

    The credentials are the values of the environment variables whose names say they hold
    one, the values given, and those `references` finds in a document.
    """

    # Whether every `*_env` field names a credential, or only one whose name says so.
    every_env_reference = False
    # Whether a credential field's float, boolean or None is redacted too. A command result
    # keeps them, so `chars_per_token` stays and an unset key reads as unset.
    every_field_type = False

    def __init__(self, extra: Iterable[str] = ()) -> None:
        self.secrets = {
            value for name, value in os.environ.items() if value and credential_name(name)
        }
        self.secrets |= {value for value in extra if value}

    def references(self, value: Any) -> None:
        """Add the credentials `value` holds in credential fields or names in `*_env` fields."""
        if isinstance(value, Mapping):
            for key, item in value.items():
                if str(key).endswith("_env") and isinstance(item, str):
                    named = self.every_env_reference or credential_field(str(key)[:-4])
                    if named and (secret := os.environ.get(item)):
                        self.secrets.add(secret)
                elif credential_field(str(key)) and isinstance(item, str) and item:
                    self.secrets.add(item)
                self.references(item)
        elif isinstance(value, list | tuple):
            for item in value:
                self.references(item)

    def text(self, value: str, extra: Iterable[str] = ()) -> str:
        """Return `value` with its credentials redacted.

        They are the known values, URL credentials, bearer values, basic authorization
        headers, credential query parameters and the values assigned to credential names.
        """
        secrets = self.secrets | {secret for secret in extra if secret}
        for secret in sorted(secrets, key=len, reverse=True):
            if len(secret) < _SHORT:
                pattern = r"(?<![\w-])" + re.escape(secret) + r"(?![\w-])"
                value = re.sub(pattern, REDACTED, value)
            else:
                value = value.replace(secret, REDACTED)
        value = _URL_CREDENTIALS.sub(r"\1" + REDACTED + "@", value)
        value = _BEARER.sub(r"\1" + REDACTED, value)
        value = _BASIC.sub(_basic, value)
        value = _QUERY.sub(r"\1" + REDACTED, value)
        return _ASSIGNED.sub(_assigned, value)

    def value(self, value: Any, keep: Callable[[str, str], bool] | None = None) -> Any:
        """Return the document `value` with its credentials redacted.

        A credential field, unless it holds None, a float or a boolean, and the argument after
        a credential option become `[REDACTED]`, and every other string passes through `text`.
        A `*_env` field keeps the variable's name, and so does a string field for which
        `keep(key, text)` is true.
        """
        if isinstance(value, Mapping):
            result = {}
            for key, item in value.items():
                if isinstance(item, str) and (
                    str(key).endswith("_env") or (keep is not None and keep(str(key), item))
                ):
                    result[key] = item
                elif credential_field(str(key)) and (
                    self.every_field_type or not isinstance(item, float | bool | None)
                ):
                    result[key] = REDACTED
                else:
                    result[key] = self.value(item, keep)
            return result
        if isinstance(value, list | tuple):
            items: list[Any] = []
            hide_next = False
            for item in value:
                items.append(REDACTED if hide_next else self.value(item, keep))
                hide_next = (
                    not hide_next
                    and isinstance(item, str)
                    and item.startswith("--")
                    and credential_field(item.removeprefix("--"))
                )
            return items
        return self.text(value) if isinstance(value, str) else value


def redact_secrets(text: str, extra: Iterable[str] = ()) -> str:
    """Return `text` with every credential this process holds, and each of `extra`, redacted."""
    return Redactor(extra).text(text)
