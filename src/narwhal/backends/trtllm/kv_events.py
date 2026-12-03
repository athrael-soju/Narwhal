"""Cache event decoder of the TensorRT-LLM backend."""

from __future__ import annotations

from ...engines.kv_events import CacheEvent, KvEventDecoder


class NoKvEvents(KvEventDecoder):
    """Decoder for an engine that publishes no cache events."""

    def decode_batch(self, payload: bytes) -> list[CacheEvent | None]:
        """Reject a batch, since TensorRT-LLM publishes no cache events."""
        raise ValueError("TensorRT-LLM publishes no cache-event stream")
