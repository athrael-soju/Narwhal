"""A staged KV handoff between a fake prefill and decode engine."""

import json

from narwhal.engines.connector import KvConnector, PrefillResult


class Staged(KvConnector):
    """Keeps the producer's state in a named file that the consumer loads."""

    name = contract_name = "staged"
    param_key = "kv"
    staged = True

    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.held: set[str] = set()

    def handoff_bound(self, lease_s: int) -> float:
        return float(lease_s)

    def prefill_params(self) -> dict:
        return {}

    def extract(self, payload: dict) -> dict:
        return dict(payload.get("kv") or {})

    def attach(self, body: dict, params: dict) -> None:
        pass

    def prefill_result(self, payload, *, url, endpoint, request_id):
        return PrefillResult(self.name, url, endpoint, request_id, json.dumps({"file": ""}))

    async def claim(self, calls, url, phase):
        self.events.append(("claim", url, phase))
        return {"slot": 3 if phase == "prefill" else 5}

    def release(self, url, phase, seat):
        self.events.append(("release", url, phase, dict(seat)))

    async def export(self, calls, url, seat, result, *, timeout_s):
        name = f"{url.rsplit('/', 1)[-1]}-{seat['slot']}.bin"
        await calls.post(
            url, f"/slots/{seat['slot']}?action=save", {"filename": name}, timeout_s=timeout_s
        )
        self.held.add(name)
        self.events.append(("export", url, name))
        return PrefillResult(
            self.name, url, result.endpoint, result.producer_request_id, json.dumps({"file": name})
        )

    async def restore(self, calls, url, seat, result, *, timeout_s):
        name = result.parameters()["file"]
        await calls.post(
            url, f"/slots/{seat['slot']}?action=restore", {"filename": name}, timeout_s=timeout_s
        )
        self.events.append(("restore", url, name))

    def discard(self, result):
        name = result.parameters()["file"]
        if name in self.held:
            self.held.discard(name)
            self.events.append(("discard", name))
