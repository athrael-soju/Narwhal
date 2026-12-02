"""OpenAI chat completion streams that the dev command tests serve."""

import json

import httpx


def chat_stream(texts: list[str], tokens: int | None, rid: str = "rid-1") -> httpx.Response:
    frames = [{"choices": [{"index": 0, "delta": {"content": text}}]} for text in texts]
    frames.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
    if tokens is not None:
        frames.append({"choices": [], "usage": {"completion_tokens": tokens}})
    wire = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)
    return httpx.Response(
        200,
        text=wire + "data: [DONE]\n\n",
        headers={"content-type": "text/event-stream", "x-request-id": rid},
    )
