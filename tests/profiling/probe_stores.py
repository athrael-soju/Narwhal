"""Profile stores, engine streams and the vLLM dialect the profiling tests share."""

import json
from dataclasses import asdict

import httpx

from narwhal.backends import load as load_backend
from narwhal.profiling.store import ProfileStore


def measured_store(path, rows):
    store = ProfileStore(path, load=False)
    for row in rows:
        store.put(row)
    path.with_suffix(".samples.json").write_text(
        json.dumps({"engines": {row.iid: {"profile": asdict(row)} for row in rows}})
    )
    return path


DIALECT = load_backend("vllm").dialect


class MeasuredStream(httpx.AsyncByteStream):
    def __init__(self, frames):
        self.frames = frames
        self.now = 0

    async def __aiter__(self):
        for frame in self.frames:
            self.now += 0.25
            if isinstance(frame, Exception):
                raise frame
            payload = frame if isinstance(frame, str) else json.dumps(frame)
            yield f"data: {payload}\n\n".encode()


def token(index, *, finish=None):
    return {"choices": [{"text": "x", "token_ids": [index], "finish_reason": finish}]}
