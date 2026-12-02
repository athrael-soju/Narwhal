"""Fleet requests: `narwhal fleet` on a Kubernetes fleet."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..spec.fleet_resource import identity as fleet_resource

FLEET_REQUEST = fleet_resource.FLEET_REQUEST
VERBS = ("status", "drain", "readmit", "reset")
ACTIONS = ("drain", "readmit", "reset")
NONCE = re.compile(r"[0-9a-f]{32}")
ENGINE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
MAX_ENGINES = 256
REQUEST_MAX_BYTES = 16 * 1024
KEPT_ANSWERS = 4
RESULT_MAX_BYTES = 32 * 1024
ERROR_MAX_BYTES = 1024
REQUEST_INTERVAL_SECONDS = 5.0
RUNNING = "a fleet request is running; retry"
# The longest drain deadline the router takes, as a request carries it.
MAX_DEADLINE_SECONDS = 86400.0


@dataclass(frozen=True)
class Request:
    """One fleet request."""

    nonce: str
    verb: str
    engines: tuple[str, ...] = ()
    deadline_s: float | None = None

    def __post_init__(self) -> None:
        problems = check(self.verb, self.engines, self.deadline_s)
        if not NONCE.fullmatch(self.nonce):
            problems.insert(0, "nonce must be 32 lowercase hex digits")
        if problems:
            raise ValueError(f"{FLEET_REQUEST}: " + "; ".join(problems))

    def value(self) -> str:
        return json.dumps(
            {
                "nonce": self.nonce,
                "verb": self.verb,
                "engines": list(self.engines),
                "deadlineS": self.deadline_s,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    @classmethod
    def parse(cls, text: object) -> Request:
        """Return the request an annotation holds, or raise ValueError for one that is refused."""
        if not isinstance(text, str) or len(text.encode()) > REQUEST_MAX_BYTES:
            raise ValueError(f"{FLEET_REQUEST} must be JSON of at most {REQUEST_MAX_BYTES} bytes")
        try:
            found = json.loads(text)
        except ValueError:
            raise ValueError(f"{FLEET_REQUEST} is not JSON") from None
        if not isinstance(found, dict) or set(found) - {"nonce", "verb", "engines", "deadlineS"}:
            raise ValueError(f"{FLEET_REQUEST} holds only nonce, verb, engines and deadlineS")
        engines = found.get("engines", [])
        deadline = found.get("deadlineS")
        if not isinstance(engines, list) or (
            deadline is not None
            and (isinstance(deadline, bool) or not isinstance(deadline, int | float))
        ):
            raise ValueError(
                f"{FLEET_REQUEST}: engines must be a list and deadlineS a number of seconds"
            )
        return cls(
            str(found.get("nonce", "")) if isinstance(found.get("nonce"), str) else "",
            str(found.get("verb", "")),
            tuple(engines),
            None if deadline is None else float(deadline),
        )


def check(verb: str, engines: Sequence[Any], deadline_s: float | None) -> list[str]:
    """Every problem of a request's verb, engines and drain deadline."""
    problems = []
    if verb not in VERBS:
        problems.append(f"verb must be one of {', '.join(VERBS)}, not {verb!r}")
    if verb in ("drain", "readmit"):
        if not engines:
            problems.append(f"{verb} names at least one engine")
    elif engines:
        problems.append(f"{verb} names no engine")
    if len(engines) > MAX_ENGINES or not all(
        isinstance(iid, str) and ENGINE.fullmatch(iid) for iid in engines
    ):
        problems.append(f"engines are at most {MAX_ENGINES} engine IDs")
    elif len(set(engines)) != len(engines):
        problems.append("engines names each engine once")
    if deadline_s is not None:
        if verb != "drain":
            problems.append("deadlineS goes with drain only")
        elif not (math.isfinite(deadline_s) and 0 < deadline_s <= MAX_DEADLINE_SECONDS):
            problems.append(f"deadlineS must be positive seconds, at most {MAX_DEADLINE_SECONDS:g}")
    return problems


def in_flight(answer: Mapping[str, Any]) -> bool:
    """Whether an answer names a request the controller still runs."""
    return "result" not in answer and not answer.get("error")


def kept(answers: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return the newest `KEPT_ANSWERS` answers, keeping an answer in flight until last."""
    found = [dict(answer) for answer in answers]
    while len(found) > KEPT_ANSWERS:
        index = next((n for n, answer in enumerate(found) if not in_flight(answer)), 0)
        found.pop(index)
    return found


def answer(request: Request, document: Mapping[str, Any], job: str) -> dict[str, Any]:
    """Return the answer that carries a request's result document, or why it is too large."""
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)
    found: dict[str, Any] = {"nonce": request.nonce, "verb": request.verb, "job": job}
    if len(text.encode()) > RESULT_MAX_BYTES:
        return {
            **found,
            "error": f"the result holds more than {RESULT_MAX_BYTES} bytes; read the action "
            "log in the fleet's run directory",
        }
    return {**found, "outcome": str(document.get("outcome")), "result": text}


def refused(nonce: str, verb: str, message: str) -> dict[str, Any]:
    """Return the answer to a request the controller did not run."""
    found = {"nonce": nonce, "error": message[:ERROR_MAX_BYTES]}
    return {**found, "verb": verb} if verb in VERBS else found
