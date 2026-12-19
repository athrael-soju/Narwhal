"""Tests for prefill time predictions, placement costs and phase loads."""

from __future__ import annotations

import pytest

from narwhal.scheduling.control import SLO
from narwhal.scheduling.costs import decode_engine_prefill
from narwhal.scheduling.health import DriftTracker
from narwhal.scheduling.prefill import (
    appended_prefill_seconds,
    batched_prefill_seconds,
    prefill_seconds,
    prefill_terms,
    queue_seconds,
    resident_prefill_seconds,
)
from narwhal.scheduling.scoring import queue_prefill
from narwhal.types import Instance, Role


@pytest.mark.parametrize(
    ("cached", "seconds"),
    [
        pytest.param({}, 1.01, id="cold"),
        pytest.param({"e0": 900}, 0.11, id="warm"),
        pytest.param({"other": 900}, 1.01, id="cached-elsewhere"),
        pytest.param({"e0": 20_000}, 1.01, id="prefix-past-the-warm-domain"),
    ],
)
def test_prefill_seconds_prices_a_cached_prefix_inside_the_warm_fit(
    make_profile, request_for, cached, seconds
):
    profile = make_profile("e0", warm=True)

    price = prefill_seconds(profile, request_for("r", 1000, cached_tokens=cached))

    assert price == pytest.approx(seconds)


@pytest.mark.parametrize(
    ("fields", "cached", "seconds"),
    [pytest.param({}, 0, 1.0, id="cold"), pytest.param({"warm": True}, 900, 0.1, id="warm")],
)
def test_batched_prefill_leaves_out_the_per_batch_constant(make_profile, fields, cached, seconds):
    profile = make_profile("e0", **fields)

    assert batched_prefill_seconds(profile, 1000, cached) == pytest.approx(seconds)


@pytest.mark.parametrize(
    ("fields", "cached", "warm", "terms"),
    [
        pytest.param({}, {}, True, (1.0, 0.01), id="cold"),
        pytest.param({"cached_ttft_c": 0.03}, {"e0": 900}, True, (0.1, 0.03), id="warm"),
        pytest.param({}, {"e0": 900}, False, (1.0, 0.01), id="warm-priced-cold"),
        pytest.param({}, {"e0": 20_000}, True, (1.0, 0.01), id="prefix-past-the-warm-domain"),
    ],
)
def test_prefill_terms_split_the_prefill_time_into_batched_time_and_constant(
    make_profile, request_for, fields, cached, warm, terms
):
    profile = make_profile("e0", warm=True, **fields)
    request = request_for("r", 1000, cached_tokens=cached)

    batched, constant = prefill_terms(profile, request, warm=warm)

    assert (batched, constant) == pytest.approx(terms)
    alone = prefill_seconds(profile, request) if warm else profile.prefill_time(1000)
    assert batched + constant == pytest.approx(alone)
    cached_tokens = cached.get("e0", 0) if warm else 0
    assert batched == pytest.approx(batched_prefill_seconds(profile, 1000, cached_tokens))


# The fixture curve takes 1 ms per token plus a constant of 10 ms, cold or warm.
@pytest.mark.parametrize(
    ("fields", "legs", "warm", "seconds"),
    [
        pytest.param({}, [], True, 0.0, id="idle"),
        pytest.param({}, [(100, {})], True, 0.11, id="one-leg-pays-the-constant"),
        pytest.param({}, [(100, {}), (200, {})], True, 0.31, id="legs-share-the-constant"),
        pytest.param({}, [(100, {}), (1000, {"e0": 900})], True, 0.21, id="warm-and-cold"),
        pytest.param(
            {"cached_ttft_c": 0.03},
            [(100, {}), (1000, {"e0": 900})],
            True,
            0.1 + 0.1 + 0.03,
            id="larger-warm-constant",
        ),
        pytest.param({}, [(100, {}), (1000, {"e0": 900})], False, 1.11, id="cold-price"),
        pytest.param(
            {"ttft_block_tokens": 64, "ttft_split": 0.05},
            [(100, {}), (128, {})],
            True,
            0.15 + 0.128 + 0.01,
            id="split-step-stays-per-prompt",
        ),
    ],
)
def test_resident_prefill_counts_the_curve_constant_once(
    make_profile, request_for, fields, legs, warm, seconds
):
    profile = make_profile("e0", warm=True, **fields)
    inst = Instance("e0", "http://e0:8000")
    inst.prefill = {
        f"r{i}": request_for(f"r{i}", length, cached_tokens=cached)
        for i, (length, cached) in enumerate(legs)
    }

    assert resident_prefill_seconds(profile, inst, warm=warm) == pytest.approx(seconds)


@pytest.mark.parametrize("estimate", ["prefill_admission_price", "prefill_ready_s"])
def test_a_prefill_behind_resident_legs_adds_its_full_prefill(build, request_for, estimate):
    scheduler = build("P")
    p0 = scheduler.monitor.instances["p0"]
    for rid, length in (("r0", 100), ("r1", 200)):
        scheduler.monitor.dispatched("p0", request_for(rid, length))

    seconds = getattr(scheduler, estimate)(request_for("r2", 300), p0)

    assert seconds == pytest.approx(0.31 + 0.31)


@pytest.mark.parametrize(
    ("queue_b", "queue_c", "seconds"),
    [
        pytest.param(None, None, 0.42, id="no-queue-time"),
        pytest.param(0.0, 0.01, 0.44, id="queue-time-of-the-curve-constant"),
        pytest.param(0.0001, 0.0, 0.44, id="queue-time-for-each-token"),
        pytest.param(0.0, 0.02, 0.47, id="queue-time-above-the-curve-constant"),
        pytest.param(0.0, 0.0, 0.42, id="no-lower-than-without-queue-time"),
    ],
)
def test_long_queue_pays_queue_time_per_prompt(
    make_profile, request_for, queue_b, queue_c, seconds
):
    # Alone, each 100-token prompt takes 0.11 s, 0.01 s of it the curve constant.
    profile = make_profile("e0", ttft_queue_b=queue_b, ttft_queue_c=queue_c)
    inst = Instance("e0", "http://e0:8000")
    inst.prefill = {f"r{i}": request_for(f"r{i}", 100) for i in range(3)}

    assert appended_prefill_seconds(profile, inst, request_for("r3", 100)) == pytest.approx(seconds)


@pytest.mark.parametrize(
    ("cached", "seconds"),
    [
        pytest.param({}, 0.02 + 0.0001 * 100, id="cold"),
        pytest.param({"e0": 60}, 0.02 + 0.0001 * 40, id="cached-prefix"),
    ],
)
def test_queue_time_counts_only_computed_tokens(make_profile, request_for, cached, seconds):
    profile = make_profile("e0", warm=True, ttft_queue_b=0.0001, ttft_queue_c=0.02)

    assert queue_seconds(profile, request_for("r0", 100, cached_tokens=cached)) == pytest.approx(
        seconds
    )


def test_queued_prompt_adds_queue_time_to_demand(make_profile):
    profile = make_profile("e0", ttft_queue_b=0.0001, ttft_queue_c=0.01)

    assert batched_prefill_seconds(profile, 100) == pytest.approx(0.1 + 0.01 + 0.01)
    assert batched_prefill_seconds(make_profile("e0"), 100) == pytest.approx(0.1)


# A sweep from 1,024 tokens prices a lone 100-token prompt as 1,024 tokens: 1.024 s plus 10 ms.
@pytest.mark.parametrize(
    ("input_len", "terms"),
    [
        pytest.param(100, (0.1, 0.934), id="below-the-sweep"),
        pytest.param(1024, (1.024, 0.01), id="shortest-swept"),
        pytest.param(2000, (2.0, 0.01), id="inside-the-sweep"),
    ],
)
def test_a_prompt_below_the_sweep_adds_its_own_tokens_to_a_shared_pass(
    make_profile, request_for, input_len, terms
):
    profile = make_profile("e0", prefill_min_tokens=1024)

    batched, constant = prefill_terms(profile, request_for("r", input_len))

    assert (batched, constant) == pytest.approx(terms)
    assert batched + constant == pytest.approx(profile.prefill_time(input_len))
    assert batched_prefill_seconds(profile, input_len) == pytest.approx(batched)


def test_a_queue_of_prompts_below_the_sweep_pays_the_lone_price_rest_once(
    make_profile, request_for
):
    profile = make_profile("e0", prefill_min_tokens=1024, ttft_queue_b=0.0, ttft_queue_c=0.001)
    inst = Instance("e0", "http://e0:8000")
    inst.prefill = {f"r{i}": request_for(f"r{i}", 100) for i in range(3)}

    # Each prompt adds its 0.1 s, every one after the first adds 1 ms of queue time, and the
    # pass pays the other 0.934 s of the lone price once.
    assert resident_prefill_seconds(profile, inst) == pytest.approx(0.3 + 0.002 + 0.934)


def test_a_decode_engine_prices_its_borrowed_prefills_with_one_constant(build, request_for):
    # Alone, each 100-token prompt takes 0.2 s; the 50-token stream decodes for 0.5 s.
    scheduler = build(
        "PD",
        profile_fields={
            "ttft_c": 0.1,
            "tpot_slope": 0.0,
            "tpot_intercept": 0.01,
            "decode_prefill_slowdown": 0.1,
            "decode_prefill_max_share": 0.52,
        },
    )
    d1 = scheduler.monitor.instances["d1"]
    scheduler.monitor.dispatched("d1", request_for("r", 100, "decode", wanted_len=50))
    for rid in ("b0", "b1"):
        scheduler.monitor.dispatched("d1", request_for(rid, 100, borrowed=True))

    lends = decode_engine_prefill(
        request_for("b2", 100),
        d1,
        monitor=scheduler.monitor,
        profiles=scheduler.profiles,
        slo=scheduler.slo,
        expected_output=lambda r: r.wanted_len,
    )

    # A stall of 0.1 + 0.1 + 0.1 + 0.2 = 0.5 s is half the time; 0.6 s would be 55%.
    assert lends is True


def test_a_prefill_cost_ranks_resident_decode_tokens_before_seconds(build, request_for):
    scheduler = build("PD")
    d1 = scheduler.monitor.instances["d1"]
    scheduler.monitor.dispatched("d1", request_for("r0", 500, "decode"))
    scheduler.monitor.dispatched("d1", request_for("r1", 100))

    assert scheduler.cost(request_for("r2", 100), d1) == (500.0, pytest.approx(0.22))


def test_a_cold_prefill_cost_ignores_cache_evidence(build, request_for, store, make_profile):
    scheduler = build("P")
    store.put(make_profile("p0", warm=True))
    request = request_for("r", 1000, cached_tokens={"p0": 900})
    p0 = scheduler.monitor.instances["p0"]

    assert scheduler.cost(request, p0)[1] == pytest.approx(0.11)
    assert scheduler.cost(request, p0, warm=False)[1] == pytest.approx(1.01)


def test_the_probation_penalty_adds_seconds_to_prefill_and_tokens_to_decode(
    build, clock, request_for
):
    scheduler = build("PD", slo=SLO(ttft_s=1.0, tpot_s=0.125), health=DriftTracker(clock=clock))
    p0, d1 = scheduler.monitor.instances["p0"], scheduler.monitor.instances["d1"]
    prefill, decode = request_for("r", 100), request_for("r", 100, "decode")

    prefill_gap = scheduler.cost(prefill, p0, probation={"p0"})[1] - scheduler.cost(prefill, p0)[1]
    decode_gap = scheduler.cost(decode, d1, probation={"d1"})[1] - scheduler.cost(decode, d1)[1]

    assert (prefill_gap, decode_gap) == (pytest.approx(1.5), pytest.approx(12.0))


def test_a_cost_on_an_engine_without_a_profile_names_the_engine(build, request_for):
    scheduler = build("PD", unprofiled=("d1",))

    with pytest.raises(KeyError, match="d1"):
        scheduler.cost(request_for("r"), scheduler.monitor.instances["d1"])


@pytest.mark.parametrize(
    ("phase", "price", "margin", "meets"),
    [
        ("prefill", 1.0, 0.0, True),
        ("prefill", 1.1, 0.0, False),
        ("prefill", 1.1, 0.2, True),
        ("decode", 0.0, 0.0, True),
        ("decode", 0.5, 0.5, False),
    ],
)
def test_meets_slo_compares_the_price_with_its_phase_budget(
    build, request_for, phase, price, margin, meets
):
    scheduler = build("PD")

    assert scheduler.meets_slo(request_for("r", phase=phase), (0.0, price), ttft_margin=margin) is (
        meets
    )


def test_decode_share_is_the_held_part_of_the_slo_headroom(build, request_for):
    scheduler = build("PD")
    d1 = scheduler.monitor.instances["d1"]
    scheduler.monitor.dispatched("d1", request_for("r0", 10_000, "decode"))

    assert scheduler.decode_share(request_for("r1", 10_000, "decode"), d1) == pytest.approx(0.5)


def test_decode_share_is_infinite_without_headroom(build, request_for):
    scheduler = build("PD", slo=SLO(ttft_s=1.0, tpot_s=0.005))

    share = scheduler.decode_share(
        request_for("r", phase="decode"), scheduler.monitor.instances["d1"]
    )

    assert share == float("inf")


@pytest.fixture
def decoding(build, clock, request_for):
    """Stream one decode request on d1 with the given token gaps."""
    scheduler = build("PD")
    monitor = scheduler.monitor

    def run(gaps: list[float], rid: str = "r1"):
        monitor.dispatched("d1", request_for(rid, 100, "decode"))
        monitor.first_token("p0", rid)
        for gap in gaps:
            clock.advance(gap)
            monitor.output_token("d1", rid)
        return scheduler

    return run


def test_decode_load_scales_the_gap_above_the_idle_floor_to_the_tpot_target(decoding):
    scheduler = decoding([0.25, 0.03, 0.03])
    scheduler.monitor.roll_interval()

    assert scheduler.decode_load(scheduler.monitor.instances["d1"]) == pytest.approx(0.5)


def test_decode_load_counts_a_stalled_stream(decoding, clock):
    scheduler = decoding([0.25, 0.03])
    scheduler.monitor.roll_interval()
    clock.advance(0.09)

    assert scheduler.decode_load(scheduler.monitor.instances["d1"]) == pytest.approx(2.0)


def test_decode_load_is_zero_without_residents(build):
    scheduler = build("PD")

    assert scheduler.decode_load(scheduler.monitor.instances["d1"]) == 0.0


def test_decode_load_is_the_plain_ratio_when_the_idle_floor_misses_the_target(
    build, request_for, clock
):
    scheduler = build("PD", slo=SLO(ttft_s=1.0, tpot_s=0.005))
    monitor = scheduler.monitor
    monitor.dispatched("d1", request_for("r1", phase="decode"))
    monitor.first_token("p0", "r1")
    monitor.output_token("d1", "r1")
    clock.advance(0.01)
    monitor.output_token("d1", "r1")
    monitor.roll_interval()

    assert scheduler.decode_load(monitor.instances["d1"]) == pytest.approx(2.0)


def test_prefill_load_is_the_larger_of_resident_and_interval_price_over_ttft(
    build, request_for, clock
):
    scheduler = build("PPD", unprofiled=("p1",))
    monitor = scheduler.monitor
    monitor.dispatched("p0", request_for("r1", 490))
    clock.advance(1.0)
    monitor.roll_interval()
    monitor.first_token("p0", "r1")

    assert scheduler.prefill_load(monitor.instances["p0"]) == pytest.approx(0.5)
    assert scheduler.prefill_load(monitor.instances["p1"]) == 0.0


@pytest.mark.parametrize(("roles", "iid"), [("PPD", "p0"), ("PD", "d1")], ids=["prefill", "lender"])
def test_pool_load_averages_the_engines_doing_a_phase(build, request_for, roles, iid):
    scheduler = build(roles)
    scheduler.monitor.dispatched(iid, request_for("r1", 990))

    assert scheduler.pool_load(Role.PREFILL) == pytest.approx(0.5)


def test_decode_pool_load_counts_decode_engines_only(build, request_for, clock):
    scheduler = build("PD")
    monitor = scheduler.monitor
    monitor.dispatched("p0", request_for("r0", 1000))
    for iid, rid in (("p0", "r1"), ("d1", "r2")):
        monitor.dispatched(iid, request_for(rid, 100, "decode"))
        monitor.first_token(iid, rid)
        monitor.output_token(iid, rid)
        clock.advance(0.5)
    prefill, decode = (scheduler.monitor.instances[iid] for iid in ("p0", "d1"))

    assert scheduler.pool_load(Role.DECODE) == scheduler.decode_load(decode)
    assert scheduler.decode_load(decode) < scheduler.decode_load(prefill)


def test_role_score_adds_queue_time_after_first_prompt(make_profile, request_for):
    def completions(**queue: float) -> list[float]:
        profiles = {"e0": make_profile("e0", **queue)}
        # A probation penalty of 1.5 s loads the engine, which holds no prompt yet.
        rows = [request_for("r0", 100), request_for("r1", 100)]
        queued = queue_prefill(rows, profiles, {"e0": 1.5}, {"e0": 0.0}, {"e0": 0})
        return [completion for completion, _ in queued]

    measured = completions(ttft_queue_b=0.0, ttft_queue_c=0.02)
    unmeasured = completions()

    assert measured[0] == pytest.approx(unmeasured[0])
    assert measured[1] == pytest.approx(unmeasured[1] + 0.02)
