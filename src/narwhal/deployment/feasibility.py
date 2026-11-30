"""Estimate, before any GPU work, whether preflight's first-token budget can fit `slo.ttft_s`.

Preflight's `slo` gate adds three terms: the calibrated first-token deadline, the prefill of the
longest calibrated input on the slowest profiled engine, and the router overhead budget. `plan`
prices each term before any engine runs, from the model's configuration, the calibration
lengths, the KV transport and the router overhead:

- The first-token deadline follows calibration's own rule, `P99_FACTOR` times a decode leg's
  first token plus `CANDIDATE_PAD_S`, plus `firstTokenMarginS`. A decode leg's first token
  waits for the input's KV to arrive, priced as the transport's fixed latency plus the KV's
  bytes over its rate, `TRANSFER`, or `ONE_HOST_TCP` for `ucx_tcp` between engines on one SSH
  host. The KV counts every layer of the model.
- The prefill is the input's floating-point operations over `PREFILL_FLOPS_PER_GPU` on each
  of the engine's GPUs: two for each active weight per token, and the causal attention's
  quadratic term.
- The router overhead is the budget, `slo.routerOverheadS`.

Each engine's GPUs and transport are the fleet's, or those `discover` derives for a fleet that
leaves them out. `plan` prices the derived topology where it has it, so `settings` reads the
deployment variables with the derived ones over them.

The constants lean slow, so the estimate leans high: preflight's measured budget is expected
between the estimate divided by `1 + MARGIN` and the estimate. `plan` fails when even the low
end exceeds `slo.ttft_s`, and warns when the estimate does.

A fleet that sets no `spec.slo.ttftS` and `spec.slo.tpotS` gets derived targets instead:
`fleet-limits` measures the same budget from the calibration and the profiles, and
`slo_targets` sets each target to its measured figure times `HEADROOM`. `plan` then reports
the estimate as the target it expects `fleet-limits` to derive.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..profiling.calibration import CANDIDATE_PAD_S, MIN_OUTPUT_TOKENS, P99_FACTOR
from ..profiling.fitting import MAX_PREFILL_FIT_MAPE
from ..profiling.store import ProfileStore
from .launch_engine.plan import MAX_DISCOVERED_CONTEXT, model_context_length

# Seconds before the first KV byte arrives, and bytes per second after, for each transport,
# counting every layer's KV. Over ucx_tcp, engine pods measured the same pace on one node and
# across two: UCX's TCP path bounds it, not the link, so the interface speed cannot price it.
# With 0.3 s plus 1.6 GB/s, preflight's measured budget came to 0.84 to 0.96 times the
# estimate at every measured length from 4,096 to 16,382 tokens, on one node with two engines
# and on two nodes with four. Over ucx_rdma between two nodes, a transfer ran at about 24 GB/s.
TRANSFER: dict[str, tuple[float, float]] = {
    "ucx_tcp": (0.3, 1.6e9),
    "ucx_rdma": (0.05, 10e9),
}
# Over ucx_tcp between engines on one SSH host, which run on the host's network rather than a
# pod network, KV crosses much faster: with two engines on one host at 8,190 tokens, the
# measured budget came to 0.92 times this estimate, against 0.62 with the pods' figures.
# Engines on several SSH hosts cross a link this has not measured, so they keep TRANSFER.
ONE_HOST_TCP = (0.05, 3e9)
# The network path between the engines: one SSH host's, or a network between pods or hosts.
ONE_HOST, NETWORK = "one host", "network"
# Floating-point operations per second of prefill on each GPU: well below the dense 16-bit
# rate of a current data-centre GPU.
PREFILL_FLOPS_PER_GPU = 100e12
# The measured budget is expected between estimate / (1 + MARGIN) and the estimate.
MARGIN = 0.25
# A derived SLO target is its measured figure times this headroom. Profiling accepts a prefill
# fit whose mean error reaches MAX_PREFILL_FIT_MAPE, so a prefill can take up to
# 1 / (1 - MAX_PREFILL_FIT_MAPE) = 1.25 times its fitted time. The decode fit's limits are
# tighter, so the same headroom covers it.
HEADROOM = round(1 / (1 - MAX_PREFILL_FIT_MAPE), 6)
# Where a fleet's SLO targets came from: `spec.slo`, or the measurements of `fleet-limits`.
CONFIGURED, DERIVED = "configured", "derived"
# The derivation's evidence that `fleet-limits` keeps in its attempt directory.
SLO_EVIDENCE = "slo-targets.json"
_DTYPE_BYTES = {"float32": 4, "float": 4, "bfloat16": 2, "float16": 2, "half": 2}


@dataclass(frozen=True)
class ModelShape:
    """The parts of a model's configuration the estimate prices."""

    layers: int
    heads: int
    head_dim: int
    kv_bytes_per_token: int
    active_parameters: int
    context: int

    @classmethod
    def of(cls, config: Mapping[str, Any]) -> ModelShape:
        """Read a Hugging Face `config.json`; raises ValueError naming a missing field."""
        text = config.get("text_config", config)

        def number(*names: str, default: int | None = None) -> int:
            for name in names:
                value = text.get(name)
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    return value
            if default is None:
                raise ValueError(f"the model's config.json has no {names[0]}")
            return default

        layers = number("num_hidden_layers", "n_layer", "num_layers")
        hidden = number("hidden_size", "n_embd", "d_model")
        heads = number("num_attention_heads", "n_head")
        kv_heads = number("num_key_value_heads", default=heads)
        head_dim = number("head_dim", default=hidden // heads)
        dtype = str(text.get("dtype") or text.get("torch_dtype") or config.get("torch_dtype"))
        width = 1 if "8" in dtype else _DTYPE_BYTES.get(dtype, 2)
        if lora := number("kv_lora_rank", default=0):
            kv = layers * (lora + number("qk_rope_head_dim", default=0)) * width
        else:
            kv = 2 * layers * kv_heads * head_dim * width
        attention = 2 * hidden * heads * head_dim + 2 * hidden * kv_heads * head_dim
        experts = number("num_experts_per_tok", default=0)
        expert_width = number("moe_intermediate_size", default=0)
        if experts and expert_width:
            shared = number("shared_expert_intermediate_size", default=0)
            mlp = 3 * hidden * (experts * expert_width + shared)
        else:
            mlp = 3 * hidden * number("intermediate_size", "n_inner", default=4 * hidden)
        return cls(
            layers,
            heads,
            head_dim,
            kv,
            layers * (attention + mlp),
            min(model_context_length(dict(config)), MAX_DISCOVERED_CONTEXT),
        )

    def prefill_s(self, tokens: int, gpus: int) -> float:
        per_token = (
            2 * self.active_parameters + 2 * self.layers * self.heads * self.head_dim * tokens
        )
        return tokens * per_token / (PREFILL_FLOPS_PER_GPU * gpus)


@dataclass(frozen=True)
class Terms:
    """The three terms of the first-token budget at one input length."""

    tokens: int
    deadline_s: float
    prefill_s: float
    overhead_s: float

    @property
    def total_s(self) -> float:
        return self.deadline_s + self.prefill_s + self.overhead_s

    def text(self) -> str:
        return (
            f"first-token deadline {self.deadline_s:.3f}s + prefill of {self.tokens} tokens "
            f"{self.prefill_s:.3f}s + router overhead {self.overhead_s:.3f}s = "
            f"{self.total_s:.3f}s"
        )


@dataclass(frozen=True)
class Settings:
    """What the estimate reads from the deployment's inputs. `ttft_s` is None when the fleet
    leaves the targets to `fleet-limits`."""

    ttft_s: float | None
    overhead_s: float
    margin_s: float
    lengths: tuple[int, ...]
    transport: str
    gpus: int
    context: int | None
    path: str = NETWORK

    def transfer(self) -> tuple[float, float]:
        """The transport's fixed latency and rate over this network path."""
        if self.transport == "ucx_tcp" and self.path == ONE_HOST:
            return ONE_HOST_TCP
        return TRANSFER[self.transport]


@dataclass(frozen=True)
class Estimate:
    """The estimate at the longest calibration length, and its verdict: `fits`, `close` or
    `exceeds`, or `derived` when the fleet sets no target to compare it with."""

    terms: Terms
    settings: Settings
    verdict: str
    longest_fit: int | None
    message: str

    def data(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "tokens": self.terms.tokens,
            "transport": self.settings.transport,
            "path": self.settings.path,
            "gpus": self.settings.gpus,
            "deadline_s": round(self.terms.deadline_s, 6),
            "prefill_s": round(self.terms.prefill_s, 6),
            "overhead_s": round(self.terms.overhead_s, 6),
            "total_s": round(self.terms.total_s, 6),
            "ttft_s": self.settings.ttft_s,
            "margin": MARGIN,
            "longest_fit": self.longest_fit,
        }


def terms(shape: ModelShape, settings: Settings, tokens: int) -> Terms:
    fixed, rate = settings.transfer()
    first_token = fixed + tokens * shape.kv_bytes_per_token / rate
    deadline = P99_FACTOR * first_token + CANDIDATE_PAD_S + settings.margin_s
    return Terms(tokens, deadline, shape.prefill_s(tokens, settings.gpus), settings.overhead_s)


def longest_fit(shape: ModelShape, settings: Settings) -> int | None:
    """The longest calibration input whose estimate fits `ttft_s` within the live context, or
    None when no input does."""
    target = settings.ttft_s
    if target is None:
        return None
    context = min(settings.context or shape.context, shape.context)
    high = context - MIN_OUTPUT_TOKENS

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
    """The estimate at the longest calibration length, with a message that names the inputs
    as `name` gives them, such as their fleet fields."""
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
                f"crosses {settings.transport} before the first token"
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


def _engines(env: Mapping[str, str]) -> list[int]:
    engine = re.compile(r"NARWHAL_NODE_([1-9][0-9]*)_(SSH|KUBERNETES_NODE)")
    return sorted({int(match[1]) for name in env if (match := engine.fullmatch(name))})


def _value(env: Mapping[str, str], node: int, field: str) -> str:
    return env.get(f"NARWHAL_NODE_{node}_{field}", env.get(f"NARWHAL_{field}", ""))


def named(env: Mapping[str, str]) -> bool:
    """Whether the deployment variables name every engine, its GPUs and its transport, so the
    estimate needs nothing `discover` derives."""
    engines = _engines(env)
    return bool(engines) and all(
        (_value(env, n, "GPU_IDS") or _value(env, n, "TENSOR_PARALLEL_SIZE"))
        and _value(env, n, "TRANSFER_TRANSPORT")
        for n in engines
    )


def settings(env: Mapping[str, str]) -> Settings:
    """The estimate's inputs from deployment variables that `plan` has already checked, with
    the topology `discover` derives over them where `plan` has it: the slowest transport any
    engine uses, the network path between the engines, and the fewest GPUs any engine has,
    one when unknown."""
    engines = _engines(env)
    hosts = {_value(env, n, "SSH") or _value(env, n, "KUBERNETES_NODE") for n in engines}
    ssh = bool(engines) and all(_value(env, n, "SSH") for n in engines)
    default = "ucx_rdma" if len(hosts) > 1 else "ucx_tcp"
    transports = {_value(env, n, "TRANSFER_TRANSPORT") or default for n in engines} or {default}
    transport = (
        "ucx_tcp" if "ucx_tcp" in transports or not transports <= set(TRANSFER) else ("ucx_rdma")
    )
    counts = []
    for n in engines:
        ids = _value(env, n, "GPU_IDS")
        tp = _value(env, n, "TENSOR_PARALLEL_SIZE")
        counts.append(int(tp) if tp.isdigit() else len(ids.split(",")) if ids else 1)
    context = env.get("NARWHAL_CONTEXT_LENGTH", "")
    ttft = env.get("NARWHAL_TTFT_S")
    return Settings(
        float(ttft) if ttft else None,
        float(env.get("NARWHAL_ROUTER_OVERHEAD_S") or 0),
        float(env.get("NARWHAL_FIRST_TOKEN_MARGIN_S") or 0),
        tuple(int(part) for part in env["NARWHAL_CALIBRATION_INPUT_TOKENS"].split(",")),
        transport,
        max(1, min(counts, default=1)),
        int(context) if context.isdigit() else None,
        ONE_HOST if ssh and len(hosts) == 1 else NETWORK,
    )


@dataclass(frozen=True)
class Targets:
    """The fleet's SLO targets and their origin, `configured` or `derived`. A derived target's
    `basis` holds the measured figures it came from."""

    ttft_s: float
    tpot_s: float
    router_overhead_s: float
    origin: str
    basis: Mapping[str, Any] = field(default_factory=dict)

    def fleet(self) -> dict[str, Any]:
        """The routers' fleet file `slo` section."""
        return {
            "ttft_s": self.ttft_s,
            "tpot_s": self.tpot_s,
            "router_overhead_s": self.router_overhead_s,
            "origin": self.origin,
        }

    def evidence(self) -> dict[str, Any]:
        """What `fleet-limits` keeps as `SLO_EVIDENCE`: the targets, and for derived targets
        the headroom and the measured figures."""
        return {**self.fleet(), **({"basis": dict(self.basis)} if self.basis else {})}

    def text(self) -> str:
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
    """The SLO targets `fleet-limits` writes into the routers' `fleet`, whose
    `engine.first_token_timeout_s` it has already set.

    A fleet that sets `ttft_s` and `tpot_s` keeps them. A fleet that sets neither gets
    preflight's own figures times `HEADROOM`:

    - `ttft_s` from the first-token budget: the deadline, the prefill of the calibration's
      longest input on the slowest profiled engine, and `router_overhead_s`;
    - `tpot_s` from the slowest profiled engine's token interval at the largest decode cohort
      it measured, or at its smallest when that is slower.

    Every profile of each of the fleet's engines counts, every role mix of a shared device
    included, so each derived target is at least preflight's figure times `HEADROOM`.
    Raises ValueError naming what is missing.
    """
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
