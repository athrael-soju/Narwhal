"""KV handoff between llama.cpp engines through saved slot files."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections.abc import Mapping
from typing import Any, ClassVar

from ...engines.connector import (
    EngineCalls,
    HandoffPhase,
    HandoffStepError,
    KvConnector,
    PrefillResult,
)
from .identity import PROPS_PATH, slot_count

SEAT_FIELD = "id_slot"
PROPS_TIMEOUT_S = 2.0


class SlotFileConnector(KvConnector):
    """Handoff that saves a producer slot to a shared file and restores it on the consumer."""

    name = "slot-file"
    contract_name = "slot-file"
    param_key: ClassVar[str] = SEAT_FIELD
    diagnostics_fields: ClassVar[tuple[str, ...]] = ("filename",)
    staged: ClassVar[bool] = True

    def __init__(self) -> None:
        self._free: dict[str, list[int]] = {}
        self._waiting: dict[str, list[asyncio.Future[int]]] = {}
        self._held: dict[str, set[int]] = {}
        self._departed: set[str] = set()
        self._router = secrets.token_hex(4)

    def handoff_bound(self, lease_s: int) -> float:
        """Seconds that a saved slot file stays usable under a KV lease."""
        return float(lease_s)

    def prefill_params(self) -> dict[str, Any]:
        """Body fields that keep the prompt in the slot after prefill."""
        return {"cache_prompt": True}

    def extract(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Handoff parameters in a payload."""
        params = payload.get(self.param_key)
        return dict(params) if isinstance(params, dict) else {}

    def attach(self, body: dict[str, Any], params: dict[str, Any]) -> None:
        """Leave the decode request without handoff fields."""
        return None

    def prefill_result(
        self, payload: dict[str, Any], *, url: str, endpoint: str, request_id: str | None
    ) -> PrefillResult:
        """Handoff descriptor of a prefill, before the slot file is saved."""
        return PrefillResult(self.name, url, endpoint, request_id, json.dumps({"filename": ""}))

    def decode_body(
        self,
        body: dict[str, Any],
        *,
        result: PrefillResult | None,
        rendezvous: dict[str, Any] | None = None,
        url: str,
        endpoint: str,
    ) -> dict[str, Any]:
        """Request body of the decode leg, with the prompt cache on."""
        if result is not None:
            self.check_handoff(result, endpoint)
        leg = {**body, "stream": True, "cache_prompt": True}
        leg.pop(self.param_key, None)
        return leg

    async def claim(self, calls: EngineCalls, url: str, phase: HandoffPhase) -> dict[str, Any]:
        """Claim a free slot on an engine, waiting for one when all are taken."""
        free = self._free.get(url)
        if free is None:
            slots = slot_count(await calls.get(url, PROPS_PATH, timeout_s=PROPS_TIMEOUT_S))
            if slots is None:
                raise HandoffStepError(502, f"{PROPS_PATH} reports no total_slots")
            free = self._free.setdefault(url, list(range(slots - 1, -1, -1)))
        if free:
            return {SEAT_FIELD: free.pop()}
        turn: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        waiting = self._waiting.setdefault(url, [])
        waiting.append(turn)
        try:
            return {SEAT_FIELD: await turn}
        except asyncio.CancelledError:
            if turn in waiting:
                waiting.remove(turn)
            elif not turn.cancelled():
                self._hand_on(url, turn.result())
            raise

    def release(self, url: str, phase: HandoffPhase, seat: Mapping[str, Any]) -> None:
        """Return a slot to its engine or to the next waiting request."""
        slot = seat.get(SEAT_FIELD)
        free = self._free.get(url)
        if free is not None and type(slot) is int and slot not in free:
            self._hand_on(url, slot)
        self._drop_departed(url)
        return None

    def forget(self, url: str) -> None:
        """Drop the slots of an engine once no request holds or awaits one."""
        self._departed.add(url)
        self._drop_departed(url)

    def _drop_departed(self, url: str) -> None:
        if url not in self._departed or self._waiting.get(url) or self._held.get(url):
            return
        self._departed.discard(url)
        for table in (self._free, self._waiting, self._held):
            table.pop(url, None)

    def _hand_on(self, url: str, slot: int) -> None:
        waiting = self._waiting.get(url, [])
        while waiting:
            turn = waiting.pop(0)
            if not turn.done():
                turn.set_result(slot)
                return
        free = self._free.get(url)
        if free is not None:
            free.append(slot)

    async def export(
        self,
        calls: EngineCalls,
        url: str,
        seat: Mapping[str, Any],
        result: PrefillResult,
        *,
        timeout_s: float,
    ) -> PrefillResult:
        """Save the prefilled slot to a file and return the result that names it."""
        held = self._held.setdefault(url, set())
        number = next(n for n in range(len(held) + 1) if n not in held)
        held.add(number)
        producer = hashlib.sha256(url.encode()).hexdigest()[:12]
        filename = f"narwhal-{self._router}-{producer}-{number}.bin"
        try:
            saved = await calls.post(
                url,
                f"/slots/{seat[SEAT_FIELD]}?action=save",
                {"filename": filename},
                timeout_s=timeout_s,
            )
        except BaseException:
            held.discard(number)
            raise
        descriptor = {"filename": filename, "file": number, "tokens": saved.get("n_saved")}
        return PrefillResult(
            result.connector,
            result.producer_url,
            result.endpoint,
            result.producer_request_id,
            json.dumps(descriptor, allow_nan=False),
        )

    async def restore(
        self,
        calls: EngineCalls,
        url: str,
        seat: Mapping[str, Any],
        result: PrefillResult,
        *,
        timeout_s: float,
    ) -> None:
        """Restore the saved slot file into the slot of the consumer."""
        filename = result.parameters().get("filename")
        if not isinstance(filename, str) or not filename:
            raise HandoffStepError(502, "the handoff names no saved slot file")
        await calls.post(
            url,
            f"/slots/{seat[SEAT_FIELD]}?action=restore",
            {"filename": filename},
            timeout_s=timeout_s,
        )
        return None

    def discard(self, result: PrefillResult) -> None:
        """Free the file number of a finished handoff for reuse."""
        number = result.parameters().get("file")
        if type(number) is int:
            self._held.get(result.producer_url, set()).discard(number)
        self._drop_departed(result.producer_url)
        return None
