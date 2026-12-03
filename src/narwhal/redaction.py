"""Redaction of credentials from text and structured values."""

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
_CREDENTIAL_FIELD = re.compile(rf"(?:^|[_-]){_CREDENTIAL_WORD}$", re.I)
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_URL_CREDENTIALS = re.compile(r"(?i)(https?://)[^/@\s]+@")
_BEARER = re.compile(r"(?i)\b(bearer\s+)[^\s\"']+")
_BASIC = re.compile(
    r"(?i:(\bauthorization[\"']?\s*[:=,]\s*[\"']?basic\s+))[^\s\"']+"
    r"|(\b(?:Basic|BASIC)[ \t]+)[^\s\"']+"
)
_QUERY = re.compile(r"(?i)([?&](?:api[_-]?key|token|password|secret|credential)=)[^&\s\"']+")
_ASSIGNED = re.compile(
    r"(?i)(?<![\w-])([\w-]*?(?:key|token|passwords?|passwd|secret|credentials?|authorization)=)"
    r"((?:\"(?:[^\"\\]|\\.)*\"|'[^']*'|[^\s\"']|[\"'])+)"
)
_QUOTED = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'")
_NUMBER = re.compile(r"\d+\.\d+")
_CLOSING = re.compile(r"[)\]},;]*")
_SHORT = 4


def credential_name(name: str) -> bool:
    """Whether the name of an environment variable suggests a credential."""
    return bool(_CREDENTIAL_NAME.search(name))


def credential_field(name: str) -> bool:
    """Whether a field name ends in a credential word."""
    return bool(_CREDENTIAL_FIELD.search(_CAMEL_BOUNDARY.sub("_", name)))


def _assigned(match: re.Match[str]) -> str:
    """Assignment with its value redacted, except a decimal number, and its quotes kept."""
    value = match[2]
    if _NUMBER.fullmatch(value):
        return match[0]
    quoted = _QUOTED.match(value)
    if quoted and _CLOSING.fullmatch(value[quoted.end() :]):
        return f"{match[1]}{value[0]}{REDACTED}{value[0]}{value[quoted.end() :]}"
    return match[1] + REDACTED


def _basic(match: re.Match[str]) -> str:
    return (match[1] or match[2]) + REDACTED


class Redactor:
    """Redactor of known secrets and of credential patterns."""

    every_env_reference = False
    every_field_type = False

    def __init__(self, extra: Iterable[str] = ()) -> None:
        self.secrets = {
            value for name, value in os.environ.items() if value and credential_name(name)
        }
        self.secrets |= {value for value in extra if value}

    def references(self, value: Any) -> None:
        """Collect the secrets that a structure holds in credential fields or names by variable."""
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
        """Text with the known secrets and the credential patterns redacted."""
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
        """Copy of a structure with its credential fields and its strings redacted."""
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
    """Text with the credentials of the environment and the extra secrets redacted."""
    return Redactor(extra).text(text)
