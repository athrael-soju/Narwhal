"""Credential redaction for command results, diagnostic bundles and deploy messages."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

REDACTED = "[REDACTED]"

_CREDENTIAL_NAME = re.compile(r"KEY|TOKEN|PASSWORD|PASSWD|SECRET|CREDENTIAL|AUTHORIZATION", re.I)
# Field names are matched in snake case, so `engineKey` reads as `engine_key`.
_CREDENTIAL_FIELD = re.compile(
    r"(?:^|[_-])(?:password[s]?|passwd|secret|token|api[_-]?key|authorization|"
    r"private[_-]?key|credential[s]?|access[_-]?key|engine[_-]?key)$",
    re.I,
)
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_URL_CREDENTIALS = re.compile(r"(?i)(https?://)[^/@\s]+@")
_AUTHORIZATION = re.compile(r"(?i)\b((?:bearer|basic)\s+)[^\s\"']+")
_QUERY = re.compile(r"(?i)([?&](?:api[_-]?key|token|password|secret|credential)=)[^&\s\"']+")
_ASSIGNED = re.compile(
    r"(?i)\b(\w*(?:KEY|TOKEN|PASSWORD|PASSWD|SECRET|CREDENTIAL|AUTHORIZATION)\w*=)"
    r"([\"']?)[^\s\"']+"
)
# A secret this short also appears inside ordinary words, so only a whole word is one.
_SHORT = 4


def credential_name(name: str) -> bool:
    """Return whether an environment variable's name says it holds a credential."""
    return bool(_CREDENTIAL_NAME.search(name))


def credential_field(name: str) -> bool:
    """Return whether a field or argument name holds a credential, in any of its spellings."""
    return bool(_CREDENTIAL_FIELD.search(_CAMEL_BOUNDARY.sub("_", name)))


class Redactor:
    """Replace credentials with `[REDACTED]`.

    The credentials are the values of the environment variables whose names say they hold
    one, the values given, and those `references` finds in a document.
    """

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
                    if secret := os.environ.get(item):
                        self.secrets.add(secret)
                elif credential_field(str(key)) and isinstance(item, str) and item:
                    self.secrets.add(item)
                self.references(item)
        elif isinstance(value, list | tuple):
            for item in value:
                self.references(item)

    def text(self, value: str, extra: Iterable[str] = ()) -> str:
        """Return `value` with its credentials redacted.

        They are the known values, URL credentials, authorization values, credential query
        parameters and credential assignments.
        """
        secrets = self.secrets | {secret for secret in extra if secret}
        for secret in sorted(secrets, key=len, reverse=True):
            if len(secret) < _SHORT:
                pattern = r"(?<![\w-])" + re.escape(secret) + r"(?![\w-])"
                value = re.sub(pattern, REDACTED, value)
            else:
                value = value.replace(secret, REDACTED)
        value = _URL_CREDENTIALS.sub(r"\1" + REDACTED + "@", value)
        value = _AUTHORIZATION.sub(r"\1" + REDACTED, value)
        value = _QUERY.sub(r"\1" + REDACTED, value)
        return _ASSIGNED.sub(r"\1\2" + REDACTED, value)

    def value(self, value: Any, keep: Callable[[str, str], bool] | None = None) -> Any:
        """Return the document `value` with its credentials redacted.

        A credential field and the argument after a credential option become `[REDACTED]`, and
        every other string passes through `text`. A `*_env` field keeps the variable's name,
        and so does a string field for which `keep(key, text)` is true.
        """
        if isinstance(value, Mapping):
            result = {}
            for key, item in value.items():
                if isinstance(item, str) and (
                    str(key).endswith("_env") or (keep is not None and keep(str(key), item))
                ):
                    result[key] = item
                elif credential_field(str(key)):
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
