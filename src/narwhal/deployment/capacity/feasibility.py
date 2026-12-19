"""First-token budget estimate from the model shape, and SLO targets derived from profiles."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...profiling.calibration import CANDIDATE_PAD_S, MIN_OUTPUT_TOKENS, P99_FACTOR, is_finite
from ...profiling.fitting import MAX_PREFILL_FIT_MAPE
from ...profiling.model import Profile
from ...profiling.store import ProfileStore
from ..launch_engine.plan import (
    DEFAULT_KV_CACHE_DTYPE,
    MAX_DISCOVERED_CONTEXT,
    MODEL_DTYPES,
    model_context_length,
)
from ..spec import topology

# Fixed delay in seconds and bytes per second of a KV transfer over each transport.
TRANSFER: dict[str, tuple[float, float]] = {
    "ucx_tcp": (0.3, 1.6e9),
    "ucx_rdma": (0.05, 10e9),
}
ONE_HOST_TCP = (0.05, 3e9)
# One SSH host with NVLink between the GPUs of every engine. The values come from the
# first-token calibrations of 29 one-host 8x B200 fleets, from 2026-12-16 to 2026-12-18. vLLM
# over NIXL fitted delays up to 0.037 s and rates down to 12.9 GB/s. SGLang over Mooncake
# nvlink_intra fitted up to 0.014 s and down to 324 GB/s. The fits leave out each engine pair's
# first transfer, which took up to 0.17 s. The default rounds the largest delay up and the
# slowest rate down.
ONE_HOST_NVLINK = (0.04, 12e9)
ONE_HOST, NETWORK = "one host", "network"
PREFILL_FLOPS_PER_GPU = 100e12
# Share of a GPU's dense BF16 peak that the estimate expects prefill to reach. B200 engines
# prefilled a 16,382-token prompt of a 27B hybrid model at 38% to 44% of it.
PREFILL_PEAK_SHARE = 0.4
# Dense BF16 peak in FLOP/s of the slowest variant of each GPU model that a GPU name matches.
DENSE_BF16_PEAKS = (
    (re.compile(r"\bG?B200\b"), 2.25e15),
    (re.compile(r"\bG?H[12]00\b"), 756e12),
    (re.compile(r"\bA100\b"), 312e12),
)
PROFILE, GPU_MODEL, DEFAULT = "profile", "gpu_model", "default"
MARGIN = 0.25
HEADROOM = round(1 / (1 - MAX_PREFILL_FIT_MAPE), 6)
CONFIGURED, DERIVED = "configured", "derived"
SLO_EVIDENCE = "slo-targets.json"
_DTYPE_BYTES = {"float32": 4, "float": 4, "bfloat16": 2, "float16": 2, "half": 2}
EIGHT_BIT_KV_CACHE_DTYPES = ("fp8", "fp8_e4m3")
MODEL_WIDTH = max(_DTYPE_BYTES[dtype] for dtype in MODEL_DTYPES)
_FULL, _WINDOW, _CHUNK, _STATE, _NO_CACHE = "full", "window", "chunk", "state", "none"
_LISTS = ("layer_types", "layers_block_type", "hybrid_override_pattern")
# Values of layer_types and layers_block_type, and the characters of hybrid_override_pattern.
_LAYER_KINDS = {
    "full_attention": _FULL,
    "attention": _FULL,
    "*": _FULL,
    "sliding_attention": _WINDOW,
    "chunked_attention": _CHUNK,
    "linear_attention": _STATE,
    "mamba": _STATE,
    "M": _STATE,
    "mlp": _NO_CACHE,
    "moe": _NO_CACHE,
    "-": _NO_CACHE,
    "E": _NO_CACHE,
}
# Layer kinds of a list or of block_types that keep a recurrent state.
_RECURRENT_KINDS = frozenset({"linear_attention", "mamba", "M", "conv", "recurrent", "hybrid"})
# Field prefixes of recurrent, interleaved, chunked or windowed layouts that the estimate
# does not read.
_UNREAD_LAYOUT = (
    "mamba",
    "mb_per_layer",
    "ssm_",
    "linear_",
    "lru",
    "attn_layer_",
    "attention_chunk",
    "attention_window",
    "block_types",
    "hybrid_layer",
    "swa_",
)
# Field prefixes of recurrent layers, whose state an every-layer estimate leaves out.
_STATE_FIELDS = ("mamba", "mb_per_layer", "ssm_", "linear_", "lru", "conv")
# Prefixes of the LongCat architectures and model types, whose decoder layers each hold two
# attention blocks.
_TWO_ATTENTION_BLOCKS = ("Longcat", "longcat")
# The sparse-attention reference caches each index key in fp8 with an fp32 scale per 128
# dimensions.
_INDEX_SCALE_DIMS = 128


class MissingField(ValueError):
    """Error for a field missing from the model's config.json."""

    def __init__(self, field: str) -> None:
        super().__init__(f"the model's config.json has no {field}")
        self.field = field


def _positive(fields: Mapping[str, Any], *names: str) -> int | None:
    for name in names:
        value = fields.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def _layer_kinds(text: Mapping[str, Any], layers: int) -> list[str] | None:
    """Kind of each layer, or None when the config names a layout the estimate does not read."""
    listed = next((text[name] for name in _LISTS if text.get(name) is not None), None)
    if listed is not None:
        if not isinstance(listed, (list, str)) or len(listed) != layers:
            return None
        kinds = [_LAYER_KINDS.get(kind) if isinstance(kind, str) else None for kind in listed]
        return None if None in kinds else [kind for kind in kinds if kind is not None]
    if interval := _positive(text, "full_attention_interval"):
        return [_STATE if (index + 1) % interval else _FULL for index in range(layers)]
    if pattern := _positive(text, "sliding_window_pattern"):
        return [_WINDOW if (index + 1) % pattern else _FULL for index in range(layers)]
    if isinstance(linear := text.get("linear_attn_config"), Mapping):
        full, recurrent = linear.get("full_attn_layers"), linear.get("kda_layers")
        if not isinstance(full, list) or not isinstance(recurrent, list):
            return None
        numbers = full + recurrent
        # The layer numbers count from 1.
        if not all(isinstance(n, int) for n in numbers) or sorted(numbers) != [
            *range(1, layers + 1)
        ]:
            return None
        return [_FULL if index + 1 in full else _STATE for index in range(layers)]
    if (
        any(name.startswith(_UNREAD_LAYOUT) for name in text)
        or _linear_types(text)
        or (text.get("sliding_window") and text.get("use_sliding_window") is not False)
    ):
        return None
    return [_FULL] * layers


def _linear_types(text: Mapping[str, Any]) -> bool:
    """Whether attn_type_list names a layer other than full attention, which it numbers 1."""
    types = text.get("attn_type_list")
    return isinstance(types, list) and any(kind != 1 for kind in types)


def _has_state(text: Mapping[str, Any]) -> bool:
    """Whether the config may name a recurrent layer, whose state an every-layer estimate omits."""
    if (
        any(name.startswith(_STATE_FIELDS) for name in text)
        or _linear_types(text)
        or _positive(text, "full_attention_interval")
    ):
        return True
    for name in (*_LISTS, "block_types"):
        listed = text.get(name)
        if isinstance(listed, (list, str)) and any(
            isinstance(kind, str) and kind in _RECURRENT_KINDS for kind in listed
        ):
            return True
    return False


def _state_bytes(text: Mapping[str, Any], width: int) -> int | None:
    """Bytes of the recurrent and convolution state of one linear-attention or Mamba layer."""
    dtype = str(text.get("mamba_ssm_cache_dtype") or text.get("mamba_ssm_dtype"))
    state_width = _DTYPE_BYTES.get(dtype, 4)
    if isinstance(linear := text.get("linear_attn_config"), Mapping):
        heads, dim = _positive(linear, "num_heads"), _positive(linear, "head_dim")
        if not heads or not dim:
            return None
        kernel = _positive(linear, "short_conv_kernel_size") or 4
        return heads * dim * dim * state_width + 3 * heads * dim * (kernel - 1) * width
    value_heads = _positive(text, "linear_num_value_heads")
    key_heads = _positive(text, "linear_num_key_heads")
    key_dim = _positive(text, "linear_key_head_dim")
    value_dim = _positive(text, "linear_value_head_dim")
    if value_heads and key_heads and key_dim and value_dim:
        kernel = _positive(text, "linear_conv_kernel_dim") or 4
        convolved = 2 * key_heads * key_dim + value_heads * value_dim
        return value_heads * key_dim * value_dim * state_width + convolved * (kernel - 1) * width
    heads = _positive(text, "mamba_num_heads", "mamba_n_heads")
    head_dim = _positive(text, "mamba_head_dim", "mamba_d_head")
    size = _positive(text, "ssm_state_size", "mamba_d_state", "mamba_state_dim")
    if heads and head_dim and size:
        groups = _positive(text, "n_groups", "mamba_n_groups", "mamba_num_groups") or 1
        kernel = _positive(text, "conv_kernel", "mamba_d_conv") or 4
        convolved = heads * head_dim + 2 * groups * size
        return heads * head_dim * size * state_width + convolved * (kernel - 1) * width
    return None


def _index_bytes(text: Mapping[str, Any]) -> int:
    """Bytes of the sparse-attention index key of one token in one layer."""
    dims = _positive(text, "index_head_dim") or 0
    return dims + dims // _INDEX_SCALE_DIMS * 4


def _two_attention_blocks(config: Mapping[str, Any]) -> bool:
    """Whether each decoder layer of the model holds two attention blocks."""
    architectures = config.get("architectures")
    names = [str(config.get("model_type"))]
    names += map(str, architectures) if isinstance(architectures, list) else []
    return any(name.startswith(_TWO_ATTENTION_BLOCKS) for name in names)


@dataclass(frozen=True)
class _LayerMap:
    per_token: float
    fixed: int
    full_layers: float
    windows: tuple[tuple[int, int], ...]


def _compressed(
    text: Mapping[str, Any],
    ratios: list[Any],
    layers: int,
    head_dim: int,
    width: int,
    kv_width: int,
) -> _LayerMap | None:
    """Layer map of a design that keeps a token window and one entry per ratio tokens."""
    window = _positive(text, "sliding_window")
    ratios = ratios[:layers]
    if not window or len(ratios) < layers:
        return None
    if not all(isinstance(r, int) and not isinstance(r, bool) and r >= 0 for r in ratios):
        return None
    # Keys and values share one head_dim entry, and a ratio of 0 keeps only the window. The
    # reference caches index keys at the model width, and only in the layers of ratio 4.
    entry = head_dim * kv_width
    index = (_positive(text, "index_head_dim") or 0) * width
    compressed = [ratio for ratio in ratios if ratio]
    return _LayerMap(
        sum((entry + (index if ratio == 4 else 0)) / ratio for ratio in compressed),
        0,
        sum(1 / ratio for ratio in compressed),
        ((window, entry),) * layers,
    )


def _layer_map(
    text: Mapping[str, Any],
    layers: int,
    kv_layer: int,
    window_kv: int,
    width: int,
    head_dim: int,
    kv_width: int,
) -> _LayerMap | None:
    """KV bytes by layer kind, or None when the config names a layout the estimate does not read."""
    if isinstance(ratios := text.get("compress_ratios"), list):
        return _compressed(text, ratios, layers, head_dim, width, kv_width)
    kinds = _layer_kinds(text, layers)
    if kinds is None:
        return None
    spans = {
        _WINDOW: _positive(text, "sliding_window"),
        _CHUNK: _positive(text, "attention_chunk_size"),
    }
    state = _state_bytes(text, width)
    if any(kind in kinds and not span for kind, span in spans.items()):
        return None
    if _STATE in kinds and state is None:
        return None
    # The last num_kv_shared_layers layers attend over the KV of earlier layers and store none.
    stored = kinds[: max(0, layers - (_positive(text, "num_kv_shared_layers") or 0))]
    index = _index_bytes(text)
    sizes = {_WINDOW: window_kv, _CHUNK: kv_layer}
    return _LayerMap(
        stored.count(_FULL) * (kv_layer + index),
        stored.count(_STATE) * (state or 0),
        kinds.count(_FULL),
        tuple(
            (spans[kind] or 0, sizes[kind] if number < len(stored) else 0)
            for number, kind in enumerate(kinds)
            if kind in spans
        ),
    )


@dataclass(frozen=True)
class ModelShape:
    """Model dimensions that price the prefill time and the KV bytes of a prompt.

    `full_layers` counts the layers that keep every token, a compressed layer as the fraction
    it keeps. `windows` holds the window and the KV bytes per token of each layer that keeps a
    window. `kv_fixed_bytes` holds the recurrent states. `every_layer` is set when the config
    names a layout the estimate does not read, so the KV counts every layer as full attention,
    and `states_left_out` when that config may also name recurrent layers. `context` is the
    context length that the config declares.
    """

    full_layers: float
    heads: int
    head_dim: int
    kv_bytes_per_token: float
    active_parameters: int
    context: int
    kv_fixed_bytes: int = 0
    windows: tuple[tuple[int, int], ...] = ()
    every_layer: bool = False
    states_left_out: bool = False

    @classmethod
    def of(cls, config: Mapping[str, Any], kv_width: int = MODEL_WIDTH) -> ModelShape:
        """Model shape read from a config.json, with KV elements of kv_width bytes."""
        text = config.get("text_config", config)

        def number(*names: str, default: int | None = None) -> int:
            if (value := _positive(text, *names)) is not None:
                return value
            if default is None:
                raise MissingField(names[0])
            return default

        layers = number("num_hidden_layers", "n_layer", "num_layers")
        blocks = decoders = layers
        if two_blocks := _two_attention_blocks(config):
            # num_hidden_layers, when set, counts the attention blocks and num_layers the
            # decoder layers.
            if _positive(text, "num_hidden_layers") is None:
                blocks = 2 * layers
            else:
                decoders = _positive(text, "num_layers") or layers // 2
        hidden = number("hidden_size", "n_embd", "d_model")
        heads = number("num_attention_heads", "n_head")
        kv_heads = number("num_key_value_heads", default=heads)
        head_dim = number("head_dim", default=hidden // heads)
        dtype = str(text.get("dtype") or text.get("torch_dtype") or config.get("torch_dtype"))
        width = 1 if "8" in dtype else _DTYPE_BYTES.get(dtype, 2)
        if lora := number("kv_lora_rank", default=0):
            kv_layer = (lora + number("qk_rope_head_dim", default=0)) * kv_width
        else:
            kv_layer = 2 * kv_heads * head_dim * kv_width
        window_kv = kv_layer
        if not lora:
            swa_heads = number("swa_num_key_value_heads", default=kv_heads)
            window_kv = 2 * swa_heads * number("swa_head_dim", default=head_dim) * kv_width
        found = _layer_map(text, blocks, kv_layer, window_kv, width, head_dim, kv_width)
        attention = 2 * hidden * heads * head_dim + 2 * hidden * kv_heads * head_dim
        experts = number("num_experts_per_tok", default=0)
        expert_width = number("moe_intermediate_size", default=0)
        if two_blocks:
            # Each decoder layer has two attention blocks, two dense MLPs and one expert layer.
            dense = number("ffn_hidden_size")
            routed = number("moe_topk", default=0) * number("expert_ffn_hidden_size", default=0)
            active = decoders * (2 * attention + 3 * hidden * (2 * dense + routed))
        elif experts and expert_width:
            shared = number("shared_expert_intermediate_size", default=0)
            active = layers * (attention + 3 * hidden * (experts * expert_width + shared))
        else:
            mlp = 3 * hidden * number("intermediate_size", "n_inner", default=4 * hidden)
            active = layers * (attention + mlp)
        every_layer = found is None
        if found is None:
            if not lora:
                # Layers of another kind may have more KV heads or wider heads.
                most_heads = max(kv_heads, number("swa_num_key_value_heads", default=0))
                widest = max(head_dim, number("swa_head_dim", default=0))
                kv_layer = 2 * most_heads * widest * kv_width
            found = _LayerMap(blocks * (kv_layer + _index_bytes(text)), 0, blocks, ())
        return cls(
            found.full_layers,
            heads,
            head_dim,
            found.per_token,
            active,
            model_context_length(dict(config)),
            found.fixed,
            found.windows,
            every_layer,
            every_layer and _has_state(text),
        )

    def kv_bytes(self, tokens: int) -> float:
        """KV bytes of a prompt: its tokens, the part of each window they fill, and the states."""
        windows = sum(min(tokens, window) * size for window, size in self.windows)
        return tokens * self.kv_bytes_per_token + windows + self.kv_fixed_bytes

    def prefill_s(self, tokens: int, gpus: int, rate: float = PREFILL_FLOPS_PER_GPU) -> float:
        """Estimated prefill time of a prompt on a number of GPUs that each reach `rate` FLOP/s."""
        attended = self.full_layers * tokens + sum(min(tokens, w) for w, _ in self.windows)
        per_token = 2 * self.active_parameters + 2 * self.heads * self.head_dim * attended
        return tokens * per_token / (rate * gpus)


@dataclass(frozen=True)
class Terms:
    """Terms of the first-token budget for one prompt length."""

    tokens: int
    deadline_s: float
    prefill_s: float
    overhead_s: float
    prefill_basis: str = ""

    @property
    def total_s(self) -> float:
        """Sum of the terms in seconds."""
        return self.deadline_s + self.prefill_s + self.overhead_s

    def text(self) -> str:
        """The terms and their sum as one line."""
        return (
            f"first-token deadline {self.deadline_s:.3f}s + prefill of {self.tokens} tokens "
            f"{self.prefill_s:.3f}s {self.prefill_basis} + router overhead "
            f"{self.overhead_s:.3f}s = {self.total_s:.3f}s"
        )


@dataclass(frozen=True)
class Measured:
    """KV transfer term of one host, fitted from a first-token calibration."""

    fixed_s: float
    bytes_per_s: float
    tokens: int


@dataclass(frozen=True)
class Settings:
    """Deployment inputs priced by the estimate."""

    ttft_s: float | None
    overhead_s: float
    margin_s: float
    lengths: tuple[int, ...]
    transport: str
    gpus: int
    context: int | None
    path: str = NETWORK
    measured: Measured | None = None
    gpu: str = ""
    profiles: tuple[Profile, ...] = ()
    nvlink: bool = False

    def prefill_rate(self) -> float | None:
        """Effective prefill FLOP/s of each GPU of the observed model, or None for another model."""
        for pattern, peak in DENSE_BF16_PEAKS:
            if pattern.search(self.gpu):
                return PREFILL_PEAK_SHARE * peak
        return None

    def prefill_source(self) -> str:
        """Source of the prefill term: the engine profiles, the GPU model or the default rate."""
        if self.profiles:
            return PROFILE
        return DEFAULT if self.prefill_rate() is None else GPU_MODEL

    def prefill_s(self, shape: ModelShape, tokens: int) -> float:
        """Prefill time of a prompt on the slowest profiled engine, or from the model shape."""
        if self.profiles:
            return max(profile.prefill_time(tokens) for profile in self.profiles)
        return shape.prefill_s(tokens, self.gpus, self.prefill_rate() or PREFILL_FLOPS_PER_GPU)

    def prefill_basis(self) -> str:
        """How the prefill term is priced, as a phrase."""
        if self.profiles:
            return "from the profile of the slowest engine"
        rate = self.prefill_rate()
        if rate is not None:
            return f"at {rate / 1e12:g} TFLOPS for each {self.gpu}"
        unknown = f", with no rate for the {self.gpu}" if self.gpu else ""
        return f"at the default {PREFILL_FLOPS_PER_GPU / 1e12:g} TFLOPS for each GPU{unknown}"

    def transfer(self) -> tuple[float, float]:
        """Fixed delay and byte rate of the KV transfer path."""
        if self.transport == "ucx_tcp" and self.path == ONE_HOST:
            if self.measured is not None:
                return self.measured.fixed_s, self.measured.bytes_per_s
            return ONE_HOST_NVLINK if self.nvlink else ONE_HOST_TCP
        return TRANSFER[self.transport]

    def kv_path(self) -> str:
        """How the KV of a prompt reaches the decode engine, as a phrase."""
        if self.transport == "ucx_tcp" and self.path == ONE_HOST:
            if self.measured is not None:
                return (
                    "moves between the GPUs of one host before the first token, with the delay "
                    "and rate that narwhal fits to the run's first-token calibration"
                )
            link = " over NVLink" if self.nvlink else ""
            return (
                f"moves between the GPUs of one host{link} before the first token, at the default "
                f"{self.transfer()[1] / 1e9:g} GB/s"
            )
        return f"crosses {self.transport} before the first token"


@dataclass(frozen=True)
class Estimate:
    """First-token budget estimate with its verdict and message."""

    terms: Terms
    settings: Settings
    verdict: str
    longest_fit: int | None
    message: str

    def data(self) -> dict[str, Any]:
        """Estimate as the fields of a command result."""
        return {
            "verdict": self.verdict,
            "tokens": self.terms.tokens,
            "transport": self.settings.transport,
            "path": self.settings.path,
            "gpus": self.settings.gpus,
            "nvlink": self.settings.nvlink,
            "prefill_source": self.settings.prefill_source(),
            "deadline_s": round(self.terms.deadline_s, 6),
            "prefill_s": round(self.terms.prefill_s, 6),
            "overhead_s": round(self.terms.overhead_s, 6),
            "total_s": round(self.terms.total_s, 6),
            "ttft_s": self.settings.ttft_s,
            "margin": MARGIN,
            "longest_fit": self.longest_fit,
        }


def terms(shape: ModelShape, settings: Settings, tokens: int) -> Terms:
    """First-token budget terms of a prompt length."""
    fixed, rate = settings.transfer()
    first_token = fixed + shape.kv_bytes(tokens) / rate
    deadline = P99_FACTOR * first_token + CANDIDATE_PAD_S + settings.margin_s
    prefill = settings.prefill_s(shape, tokens)
    return Terms(tokens, deadline, prefill, settings.overhead_s, settings.prefill_basis())


def calibrated(
    shape: ModelShape, document: Mapping[str, Any], lengths: tuple[int, ...]
) -> Measured | None:
    """Transfer term whose deadline covers a calibration's candidate deadlines, or None."""
    worst: dict[int, tuple[int, float]] = {}
    for row in document.get("groups") or []:
        if not isinstance(row, dict):
            return None
        target, tokens = row.get("target_input_tokens"), row.get("actual_input_tokens_max")
        candidate = row.get("candidate_deadline_s")
        if type(target) is not int or type(tokens) is not int or not is_finite(candidate):
            return None
        found = worst.get(target, (0, 0.0))
        worst[target] = (max(found[0], tokens), max(found[1], candidate))
    if len(worst) < 2 or max(worst) < max(lengths):
        return None
    # Invert terms() (excluding settings.margin_s) to pair each length's KV bytes with its
    # worst-case first-token time.
    points = [
        (shape.kv_bytes(tokens), (candidate - CANDIDATE_PAD_S) / P99_FACTOR)
        for tokens, candidate in worst.values()
    ]
    mean_x = sum(x for x, _ in points) / len(points)
    mean_y = sum(y for _, y in points) / len(points)
    spread = sum((x - mean_x) ** 2 for x, _ in points)
    slope = (
        max(0.0, sum((x - mean_x) * (y - mean_y) for x, y in points) / spread) if spread else 0.0
    )
    if not math.isfinite(slope):
        return None
    fixed = max(y - slope * x for x, y in points)
    return Measured(max(0.0, fixed), 1 / slope if slope else math.inf, max(worst))


def longest_fit(shape: ModelShape, settings: Settings) -> int | None:
    """Longest prompt length whose estimate fits the TTFT target."""
    target = settings.ttft_s
    if target is None:
        return None
    # Without a fleet context length, the launch caps the model's context.
    context = min(settings.context or MAX_DISCOVERED_CONTEXT, shape.context)
    high = context - MIN_OUTPUT_TOKENS
    if settings.measured is not None:
        high = min(high, settings.measured.tokens)

    def fits(tokens: int) -> bool:
        return terms(shape, settings, tokens).total_s <= target

    if high < 1 or not fits(1):
        return None
    low = 1
    while low < high:
        middle = (low + high + 1) // 2
        if fits(middle):
            low = middle
        else:
            high = middle - 1
    return low


def estimate(
    shape: ModelShape, settings: Settings, name: Callable[[str], str] = lambda n: n
) -> Estimate:
    """Estimate the first-token budget of the longest calibration length against the TTFT target."""
    found = terms(shape, settings, max(settings.lengths))
    ttft, lengths = name("NARWHAL_TTFT_S"), name("NARWHAL_CALIBRATION_INPUT_TOKENS")
    target = settings.ttft_s
    if target is None:
        message = (
            f"{ttft} is not set, so fleet-limits derives it as the measured first-token "
            f"budget times {HEADROOM:g}: about {found.total_s * HEADROOM:.3f}s from the "
            f"estimate {found.text()}"
        )
        return Estimate(found, settings, DERIVED, None, message)
    fit = longest_fit(shape, settings)
    advice = (
        f"The longest calibration length the estimate fits is {fit}; end {lengths} there, or "
        f"raise {ttft}"
        if fit
        else f"No calibration length fits; raise {ttft}"
    )
    low = found.total_s / (1 + MARGIN)
    if low > target:
        if found.deadline_s - settings.margin_s - CANDIDATE_PAD_S >= found.prefill_s:
            term = (
                f"The first-token deadline does not fit: the KV of {found.tokens} tokens "
                + settings.kv_path()
            )
        else:
            term = f"The prefill of {found.tokens} tokens does not fit"
        message = (
            f"the first-token budget cannot fit slo.ttft_s {target:.3f}s: the estimate "
            f"{found.text()} is above it by more than its {MARGIN:.0%} margin. {term}. {advice}"
        )
        return Estimate(found, settings, "exceeds", fit, message)
    if found.total_s > target:
        message = (
            f"the first-token budget may not fit slo.ttft_s {target:.3f}s: the estimate "
            f"{found.text()} is within its {MARGIN:.0%} margin of it. {advice}"
        )
        return Estimate(found, settings, "close", fit, message)
    message = f"the first-token budget estimate {found.text()} fits slo.ttft_s {target:.3f}s"
    return Estimate(found, settings, "fits", fit, message)


def engines(env: Mapping[str, str]) -> list[int]:
    """Node numbers of the engines named in the environment."""
    engine = re.compile(r"NARWHAL_NODE_([1-9][0-9]*)_(SSH|KUBERNETES_NODE)")
    return sorted({int(match[1]) for name in env if (match := engine.fullmatch(name))})


def _value(env: Mapping[str, str], node: int, field: str) -> str:
    return env.get(f"NARWHAL_NODE_{node}_{field}", env.get(f"NARWHAL_{field}", ""))


def named(env: Mapping[str, str]) -> bool:
    """Whether the environment names the GPUs and the transport of every engine."""
    numbers = engines(env)
    return bool(numbers) and all(
        (_value(env, n, "GPU_IDS") or _value(env, n, "TENSOR_PARALLEL_SIZE"))
        and _value(env, n, "TRANSFER_TRANSPORT")
        for n in numbers
    )


def kv_cache_dtype(env: Mapping[str, str]) -> str:
    """KV cache dtype of the engines in the deployment environment."""
    return env.get("NARWHAL_KV_CACHE_DTYPE", DEFAULT_KV_CACHE_DTYPE)


def kv_width(env: Mapping[str, str]) -> int:
    """Bytes of one KV cache element under the KV cache dtype of the engines."""
    return 1 if kv_cache_dtype(env) in EIGHT_BIT_KV_CACHE_DTYPES else MODEL_WIDTH


def declares_eight_bit_kv(config: Mapping[str, Any]) -> bool:
    """Whether a config.json has an 8-bit KV cache in its quantization_config."""
    quantization = config.get("quantization_config")
    if not isinstance(quantization, Mapping):
        return False
    algorithm = quantization.get("kv_cache_quant_algo")
    scheme = quantization.get("kv_cache_scheme")
    return (
        (isinstance(algorithm, str) and algorithm.upper() == "FP8")
        # AutoFP8 writes the kv_cache_scheme "static" for an FP8 KV cache.
        or scheme == "static"
        or (isinstance(scheme, Mapping) and scheme.get("num_bits") == 8)
    )


def settings(env: Mapping[str, str]) -> Settings:
    """Estimate settings read from the deployment environment."""
    numbers = engines(env)
    hosts = {_value(env, n, "SSH") or _value(env, n, "KUBERNETES_NODE") for n in numbers}
    ssh = bool(numbers) and all(_value(env, n, "SSH") for n in numbers)
    default = "ucx_rdma" if len(hosts) > 1 else "ucx_tcp"
    # Index 0 selects the fleet-wide values.
    priced = numbers or [0]
    transports = {_value(env, n, "TRANSFER_TRANSPORT") or default for n in priced}
    transport = (
        "ucx_tcp" if "ucx_tcp" in transports or not transports <= set(TRANSFER) else ("ucx_rdma")
    )
    per_engine = topology.gpus_per_engine(env) or 1
    counts = []
    for n in priced:
        ids = _value(env, n, "GPU_IDS")
        tp = _value(env, n, "TENSOR_PARALLEL_SIZE")
        counts.append(int(tp) if tp.isdigit() else len(ids.split(",")) if ids else per_engine)
    context = env.get("NARWHAL_CONTEXT_LENGTH", "")
    ttft = env.get("NARWHAL_TTFT_S")
    return Settings(
        float(ttft) if ttft else None,
        float(env.get("NARWHAL_ROUTER_OVERHEAD_S") or 0),
        float(env.get("NARWHAL_FIRST_TOKEN_MARGIN_S") or 0),
        tuple(int(part) for part in env["NARWHAL_CALIBRATION_INPUT_TOKENS"].split(",")),
        transport,
        max(1, min(counts)),
        int(context) if context.isdigit() else None,
        ONE_HOST if ssh and len(hosts) == 1 else NETWORK,
    )


@dataclass(frozen=True)
class Targets:
    """SLO targets of a fleet, with their origin and the basis of derived targets."""

    ttft_s: float
    tpot_s: float
    router_overhead_s: float
    origin: str
    basis: Mapping[str, Any] = field(default_factory=dict)

    def fleet(self) -> dict[str, Any]:
        """Targets as fleet configuration fields."""
        return {
            "ttft_s": self.ttft_s,
            "tpot_s": self.tpot_s,
            "router_overhead_s": self.router_overhead_s,
            "origin": self.origin,
        }

    def evidence(self) -> dict[str, Any]:
        """Targets as evidence, with the basis of derived targets."""
        return {**self.fleet(), **({"basis": dict(self.basis)} if self.basis else {})}

    def text(self) -> str:
        """Targets and their origin as one line."""
        line = f"slo.ttft_s {self.ttft_s:g}s, slo.tpot_s {self.tpot_s:g}s, {self.origin}"
        if self.origin != DERIVED:
            return line
        basis = self.basis
        return (
            f"{line}: {HEADROOM:g} times the first-token budget {basis['first_token_budget_s']:g}s "
            f"and {HEADROOM:g} times {basis['decode_engine']}'s token interval "
            f"{basis['token_interval_s']:g}s"
        )


def _longest_input(calibration: Mapping[str, Any]) -> int:
    lengths = calibration.get("input_tokens")
    if (
        not isinstance(lengths, list)
        or not lengths
        or not all(isinstance(n, int) and not isinstance(n, bool) and n > 0 for n in lengths)
    ):
        raise ValueError("the first-token calibration names no input lengths")
    return max(lengths)


def slo_targets(
    fleet: Mapping[str, Any],
    *,
    ttft_s: float | None,
    tpot_s: float | None,
    router_overhead_s: float,
    calibration: Mapping[str, Any],
    profiles: Path,
) -> Targets:
    """Configured SLO targets, or targets derived from the slowest profiled engines."""
    if (ttft_s is None) != (tpot_s is None):
        raise ValueError("set both spec.slo.ttftS and spec.slo.tpotS, or neither")
    if ttft_s is not None and tpot_s is not None:
        return Targets(ttft_s, tpot_s, router_overhead_s, CONFIGURED)
    deadline = fleet.get("engine", {}).get("first_token_timeout_s")
    if not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
        raise ValueError("the routers' fleet names no first-token deadline")
    longest = _longest_input(calibration)
    engines = {str(engine["iid"]) for engine in fleet.get("engines", [])}
    rows = [row for row in ProfileStore(profiles).all_profiles() if row.iid in engines]
    if missing := sorted(engines - {row.iid for row in rows}):
        raise ValueError(
            f"cannot derive the SLO targets: no profile for {', '.join(missing)}; "
            "set spec.slo.ttftS and spec.slo.tpotS"
        )
    prefill = max(rows, key=lambda row: row.prefill_time(longest))
    prefill_s = prefill.prefill_time(longest)
    budget = deadline + prefill_s + router_overhead_s
    cohorts: list[tuple[float, str, int, int]] = []
    for row in rows:
        bounds = (
            row.decode_min_kv_tokens,
            row.decode_min_requests,
            row.decode_max_kv_tokens,
            row.decode_max_requests,
        )
        if any(bound is None for bound in bounds):
            raise ValueError(
                f"cannot derive slo.tpot_s: {row.iid}'s profile has no measured decode "
                "bounds; set spec.slo.ttftS and spec.slo.tpotS"
            )
        low_tokens, low_requests, high_tokens, high_requests = (int(b or 0) for b in bounds)
        cohorts += [
            (row.token_interval(low_tokens, low_requests), row.iid, low_requests, low_tokens),
            (row.token_interval(high_tokens, high_requests), row.iid, high_requests, high_tokens),
        ]
    interval, decode_engine, requests, tokens = max(cohorts)
    if interval <= 0:
        raise ValueError(
            f"cannot derive slo.tpot_s: {decode_engine}'s profiled token interval is not "
            "positive; set spec.slo.ttftS and spec.slo.tpotS"
        )
    basis = {
        "headroom": HEADROOM,
        "first_token_budget_s": round(budget, 6),
        "deadline_s": round(float(deadline), 6),
        "prefill_engine": prefill.iid,
        "input_tokens": longest,
        "prefill_s": round(prefill_s, 6),
        "router_overhead_s": router_overhead_s,
        "decode_engine": decode_engine,
        "decode_requests": requests,
        "decode_kv_tokens": tokens,
        "token_interval_s": round(interval, 6),
    }
    return Targets(
        round(budget * HEADROOM, 6),
        round(interval * HEADROOM, 6),
        router_overhead_s,
        DERIVED,
        basis,
    )
