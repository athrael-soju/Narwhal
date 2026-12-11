"""Tests for the serving policy, the retry budget, failure reasons and error responses."""

from __future__ import annotations

import errno
import json

import httpx
import pytest

from narwhal.engines.client import EngineError
from narwhal.engines.connector import HandoffExpired
from narwhal.engines.wire import LocalResourceError
from narwhal.serving.admission import PlacementRefused, QueueExpired
from narwhal.serving.outcomes import (
    NoEngine,
    RequestExpired,
    ResponseLimitExceeded,
    RouterHeld,
    error_response,
    failure_reason,
)
from narwhal.serving.policy import ServingPolicy
from narwhal.serving.retry import RetryBudget, RetryPolicy, leg_failure_reason, transient


def engine_error(status: int) -> EngineError:
    """Decode engine error with a status."""
    return EngineError("decode", "http://d0:8000", status, "detail")


@pytest.mark.parametrize(
    ("fields", "match"),
    [
        ({"queue_capacity": -1}, "queue_capacity"),
        ({"retry_budget": 1.5}, "retry_budget"),
        ({"max_attempts": 4}, "max_attempts"),
        ({"max_attempts": True}, "max_attempts"),
        ({"max_request_bytes": 0}, "max_request_bytes"),
        ({"max_response_bytes": "1"}, "max_response_bytes"),
        ({"max_journal_bytes": 0}, "max_journal_bytes"),
        ({"max_journal_bytes": 1024 * 1024 - 1}, "max_journal_bytes"),
        ({"queue_timeout_s": float("nan")}, "queue_timeout_s"),
        ({"retry_replenish": -0.1}, "retry_replenish"),
        ({"queue_capacity": 2}, "queue_timeout_s"),
        ({"retry_base_s": 0.0}, "retry_base_s"),
        ({"retry_base_s": 2.0, "retry_cap_s": 1.0}, "retry_cap_s"),
        ({"retry_replenish": 1.5}, "retry_replenish"),
        ({"prefill_on_decode": 1}, "prefill_on_decode"),
        ({"media_domains": "a.example"}, "media_domains"),
        ({"media_domains": ["https://a.example"]}, "media_domains"),
        ({"media_domains": ["A.example"]}, "media_domains"),
    ],
    ids=[
        "negative-queue",
        "fractional-budget",
        "too-many-attempts",
        "boolean-attempts",
        "zero-request-bytes",
        "string-response-bytes",
        "zero-journal-bytes",
        "journal-bytes-below-one-mebibyte",
        "nan-timeout",
        "negative-replenish",
        "queue-without-timeout",
        "zero-base",
        "base-over-cap",
        "replenish-over-one",
        "integer-flag",
        "media-domains-string",
        "media-domains-url",
        "media-domains-case",
    ],
)
def test_validate_rejects_a_setting_naming_it(fields, match):
    with pytest.raises(ValueError, match=match):
        ServingPolicy(**fields).validate()


def test_validate_accepts_a_journal_limit_of_one_mebibyte():
    ServingPolicy(max_journal_bytes=1024 * 1024).validate()


def test_retry_policy_carries_the_attempt_and_delay_settings():
    policy = ServingPolicy(max_attempts=3, retry_base_s=0.2, retry_cap_s=0.5).retry_policy()

    assert policy == RetryPolicy(3, 0.2, 0.5)


@pytest.mark.parametrize(("attempts", "delay"), [(1, 0.1), (2, 0.2), (3, 0.4), (5, 1.0)], ids=str)
def test_retry_delay_doubles_per_attempt_up_to_the_cap(attempts, delay):
    assert RetryPolicy(3, 0.1, 1.0).delay(attempts, lambda: 1.0) == pytest.approx(delay)


def test_a_retry_budget_spends_reserved_credits_and_earns_them_back():
    budget = RetryBudget(1, 0.5)

    assert budget.reserve()
    assert not budget.reserve()
    budget.spend()
    budget.succeeded()

    assert (budget.available, budget.spent, budget.denied) == (0.5, 1, 1)


def test_a_released_reservation_returns_its_credit():
    budget = RetryBudget(1, 0.0)
    budget.reserve()

    budget.release()

    assert budget.available == 1.0


def test_successes_never_raise_credit_above_capacity():
    budget = RetryBudget(2, 1.0)

    budget.succeeded()

    assert budget.available == 2.0


@pytest.mark.parametrize(
    ("exc", "retryable", "leg_reason"),
    [
        (HandoffExpired("late"), True, "engine_dead"),
        (engine_error(503), True, "engine_error"),
        (engine_error(429), True, "overloaded"),
        (engine_error(400), False, None),
        (httpx.PoolTimeout("pool"), False, "local_pool"),
        (LocalResourceError("no descriptor"), False, "local_resource"),
        (httpx.ConnectError("refused"), True, "engine_dead"),
        (httpx.ReadTimeout("slow"), True, "timeout"),
        (httpx.RemoteProtocolError("closed"), True, "engine_dead"),
        (ValueError("bad"), False, "engine_dead"),
    ],
    ids=[
        "handoff-expired",
        "engine-503",
        "engine-429",
        "engine-400",
        "pool-timeout",
        "local-resource",
        "connect",
        "read-timeout",
        "protocol",
        "other",
    ],
)
def test_failures_classify_for_retry_and_quarantine(exc, retryable, leg_reason):
    assert transient(exc) is retryable
    assert leg_failure_reason(exc) == leg_reason


def test_a_timeout_error_is_a_timeout_leg_failure():
    assert leg_failure_reason(TimeoutError()) == "timeout"


def out_of_descriptors() -> httpx.ConnectError:
    """Connect error that httpx raises when the router has no file descriptor left."""
    error = httpx.ConnectError("All connection attempts failed")
    error.__context__ = OSError(errno.EMFILE, "Too many open files")
    return error


def wrapped(cause: BaseException) -> EngineError:
    """Engine error raised from a cause."""
    error = engine_error(502)
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (RequestExpired("late"), "deadline"),
        (QueueExpired(), "queue_timeout"),
        (QueueExpired(at_deadline=True), "deadline"),
        (PlacementRefused(3.0, cause="tpot"), "tpot"),
        (NoEngine("none"), "no_engine"),
        (RouterHeld("wave"), "not_ready"),
        (HandoffExpired("late"), "handoff"),
        (ResponseLimitExceeded("big"), "response_limit"),
        (wrapped(httpx.ConnectError("refused")), "engine_unreachable"),
        (engine_error(429), "engine_overloaded"),
        (engine_error(504), "engine_timeout"),
        (engine_error(404), "engine_rejected"),
        (engine_error(500), "engine_error"),
        (httpx.PoolTimeout("pool"), "local_pool"),
        (LocalResourceError("no descriptor"), "local_resource"),
        (wrapped(out_of_descriptors()), "local_resource"),
        (httpx.ConnectTimeout("slow"), "engine_unreachable"),
        (TimeoutError(), "engine_timeout"),
        (httpx.ReadError("reset"), "engine_connection"),
        (ValueError("bad"), "invalid_response"),
        (RuntimeError("bug"), "internal"),
    ],
    ids=lambda value: value if isinstance(value, str) else type(value).__name__,
)
def test_failure_reason_names_the_bounded_outcome_reason(exc, reason):
    assert failure_reason(exc, deadline_passed=False) == reason


def test_a_queue_expiry_after_the_deadline_is_a_deadline_expiry():
    assert failure_reason(QueueExpired(), deadline_passed=True) == "deadline"


def test_error_response_carries_the_type_message_and_fields():
    response = error_response(429, "server_overloaded_error", "busy", code="x")

    assert response.status_code == 429
    assert json.loads(response.body) == {
        "error": {"message": "busy", "type": "server_overloaded_error", "code": "x"}
    }


def test_error_response_refuses_an_unregistered_status_and_type():
    with pytest.raises(ValueError, match="HTTP 418 teapot"):
        error_response(418, "teapot", "no")
