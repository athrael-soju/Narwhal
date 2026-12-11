"""Serving policy settings."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from .retry import RetryPolicy

MIN_JOURNAL_BYTES = 1024 * 1024
_LABEL = r"[a-z0-9]([-a-z0-9]*[a-z0-9])?"
_HOST = re.compile(rf"{_LABEL}(\.{_LABEL})*")


def check_media_domains(name: str, value: Any) -> None:
    """Reject a setting that is not a list of lowercase host names."""
    if not isinstance(value, list) or not all(
        isinstance(host, str) and _HOST.fullmatch(host) for host in value
    ):
        raise ValueError(f"{name} must be a list of lowercase host names without a scheme or port")


@dataclass(frozen=True)
class ServingPolicy:
    """Queue, retry, body size, prefill placement and media settings of the serving path."""

    queue_capacity: int = 0
    queue_timeout_s: float = 0.0
    max_attempts: int = 2
    retry_base_s: float = 0.1
    retry_cap_s: float = 1.0
    retry_budget: int = 10
    retry_replenish: float = 0.1
    max_request_bytes: int = 4 * 1024 * 1024
    max_response_bytes: int = 16 * 1024 * 1024
    max_journal_bytes: int = 256 * 1024 * 1024
    prefill_on_decode: bool = False
    media_domains: list[str] = field(default_factory=list)
    media_min_pixels: int = 0
    media_max_pixels: int = 0

    def validate(self) -> None:
        """Reject serving settings that are out of range."""
        for name in ("queue_capacity", "retry_budget", "media_min_pixels", "media_max_pixels"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"serving.{name} must be a nonnegative integer")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 3:
            raise ValueError("serving.max_attempts must be an integer between 1 and 3")
        for name in ("max_request_bytes", "max_response_bytes", "max_journal_bytes"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"serving.{name} must be a positive integer")
        if self.max_journal_bytes < MIN_JOURNAL_BYTES:
            raise ValueError(f"serving.max_journal_bytes must be at least {MIN_JOURNAL_BYTES}")
        for name in (
            "queue_timeout_s",
            "retry_base_s",
            "retry_cap_s",
            "retry_replenish",
        ):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"serving.{name} must be finite and nonnegative")
        if self.queue_capacity and self.queue_timeout_s <= 0:
            raise ValueError("serving.queue_capacity requires positive serving.queue_timeout_s")
        if self.retry_base_s <= 0 or self.retry_cap_s < self.retry_base_s:
            raise ValueError("serving retry delays require 0 < retry_base_s <= retry_cap_s")
        if self.retry_replenish > 1:
            raise ValueError("serving.retry_replenish must not exceed one credit per request")
        if type(self.prefill_on_decode) is not bool:
            raise ValueError("serving.prefill_on_decode must be a boolean")
        check_media_domains("serving.media_domains", self.media_domains)
        if 0 < self.media_max_pixels < self.media_min_pixels:
            raise ValueError(
                f"serving.media_max_pixels {self.media_max_pixels} is below "
                f"serving.media_min_pixels {self.media_min_pixels}"
            )

    def retry_policy(self) -> RetryPolicy:
        """Retry policy built from the serving settings."""
        return RetryPolicy(self.max_attempts, self.retry_base_s, self.retry_cap_s)
