"""Tests for prefill and decode demand estimates and learned output lengths."""

from __future__ import annotations

import math

import pytest

from narwhal.profiling.model import Profile
from narwhal.scheduling.control import SLO
from narwhal.scheduling.demand import Arrival, Demand, DemandModel, rounded


@pytest.fixture
def model(build, clock):
    """Demand model over two prefill engines and one decode engine, 10 s after start."""
    scheduler = build("PPD")
    model = DemandModel(scheduler.monitor, scheduler, clock, window_s=60.0, bucket_s=1.0)
    clock.advance(10.0)
    return model


def price(model, clock, **kwargs):
    """Prefill and decode demand over the 60 s window."""
    return model.estimate(clock(), window_s=60.0, step_s=1.0, **kwargs)


def test_prefill_demand_is_the_batched_prefill_time_per_second(model, clock):
    for _ in range(5):
        model.saw_arrival(1000)

    prefill, _ = price(model, clock)

    assert prefill == pytest.approx(0.5)
    assert model.last_demand.arrivals == 5
    assert model.last_demand.complete is True


def test_arrival_demand_ignores_number_of_identical_engines(build, clock):
    demand = []
    for roles in ("PD", "PPPPPPPPD"):
        scheduler = build(roles)
        model = DemandModel(scheduler.monitor, scheduler, clock, window_s=60.0, bucket_s=1.0)
        model.saw_arrival(200)
        demand.append(model.estimate(clock() + 10.0, window_s=60.0, step_s=1.0)[0])

    assert demand[0] == demand[1]


def test_unsized_offers_scale_prefill_demand_by_the_parsed_mean(model, clock):
    for _ in range(4):
        model.saw_arrival(1000)
    model.unsized_pending = 2
    model.resolve_unsized(at=clock(), retain=True)
    model.resolve_unsized(at=clock(), retain=False)

    prefill, _ = price(model, clock)

    assert prefill == pytest.approx(0.5)
    assert (model.last_demand.unsized_offers, model.arrival_count()) == (1, 5)


def test_demand_is_incomplete_with_unsized_offers_alone(model, clock):
    model.unsized_pending = 1

    assert price(model, clock) == (0.0, 0.0)
    assert model.last_demand.complete is False


def test_a_horizon_estimate_leaves_last_demand_unchanged(model, clock):
    model.saw_arrival(1000)

    price(model, clock, horizon_s=5.0)

    assert model.last_demand.arrivals == 0


def test_arrivals_past_the_profiled_prompt_range_are_counted(build, clock, store, make_profile):
    scheduler = build("PD", profile_fields={"prefill_max_tokens": 500})
    model = DemandModel(scheduler.monitor, scheduler, clock, window_s=60.0, bucket_s=1.0)
    model.saw_arrival(400)
    model.saw_arrival(800)

    price(model, clock)

    assert model.last_demand.arrivals_beyond_profile == 1


def test_a_resized_arrival_prices_warm_on_the_engine_that_caches_it(
    model, clock, store, make_profile
):
    store.put(make_profile("p1", warm=True))
    observation = model.saw_arrival(10, wanted_len=10)

    model.resize_arrival(observation, 1000, 10, at=clock(), cached_tokens={"p1": 900})
    prefill, _ = price(model, clock)

    assert prefill == pytest.approx(0.01)
    assert [row.value for row in model.arrivals.rows()] == [Arrival(1000, (("p1", 900),))]


def test_reprice_arrival_follows_a_requests_new_cache_evidence(model, clock, request_for):
    arrival, _ = model.saw_arrival(1000)
    request = request_for("r", 1000, arrived_at=clock(), demand_arrival=arrival)
    request.cached_tokens = {"p0": 900}

    model.reprice_arrival(request)

    assert request.demand_arrival.value == Arrival.of(1000, {"p0": 900})


def test_decode_demand_grows_with_expected_output(model, clock):
    for _ in range(5):
        model.saw_arrival(100, wanted_len=100)
    _, short = price(model, clock)
    for _ in range(5):
        model.saw_arrival(100, wanted_len=1000)

    _, long = price(model, clock)

    assert 0.0 < short < long
    assert model.last_demand.complete is True


def test_a_measured_handoff_raises_decode_demand_for_short_outputs(model, clock, request_for):
    monitor = model.monitor
    for n, delay in enumerate((0.0, 0.25)):
        monitor.dispatched("d2", request_for(f"r{n}", phase="decode"))
        monitor.first_token("p0", f"r{n}")
        clock.advance(delay)
        monitor.output_token("d2", f"r{n}")
    monitor.roll_interval()
    for _ in range(100):
        model.saw_arrival(100, wanted_len=4)

    _, measured = price(model, clock)
    monitor.roll_interval()
    _, unmeasured = price(model, clock)

    assert model.scheduler.handoff_s() == 0.0
    assert measured > 4 * unmeasured > 0.0


def test_decode_demand_is_incomplete_without_an_output_estimate(model, clock):
    model.saw_arrival(100, wanted_len=0)

    price(model, clock)

    assert model.last_demand.complete is False


def test_decode_demand_is_incomplete_for_output_the_profiles_cannot_serve(build, clock):
    scheduler = build("PD", profile_fields={"decode_min_output_tokens": 500})
    model = DemandModel(scheduler.monitor, scheduler, clock, window_s=60.0, bucket_s=1.0)
    model.saw_arrival(100, wanted_len=10)

    price(model, clock)

    assert model.last_demand.complete is False


def test_resident_decode_sets_a_floor_under_decode_demand(model, clock, request_for):
    model.monitor.dispatched("d2", request_for("r0", 20_000, "decode"))

    model.sample()

    assert price(model, clock)[1] == pytest.approx(0.5)


def test_three_completions_teach_the_fraction_of_the_requested_output(model, request_for):
    for observed in (40, 50, 60):
        model.saw_completion(100, 100, observed)

    estimate = model.output_estimator()

    assert estimate(request_for("r", 100, wanted_len=100)) == 50
    assert estimate(request_for("r", 100, wanted_len=1000)) == 1000
    assert estimate(request_for("r", 100)) == 50
    assert estimate(request_for("r", 5000)) == 50


def test_fewer_than_three_completions_keep_the_requested_output(model, request_for):
    model.saw_completion(100, 100, 10)

    assert model.output_estimator()(request_for("r", 100, wanted_len=100)) == 100


def test_output_estimates_refresh_once_per_window(model, request_for, clock):
    estimate = model.output_estimator()
    for observed in (40, 50, 60):
        model.saw_completion(100, 100, observed)

    assert model.output_estimator()(request_for("r", 100, wanted_len=100)) == 100
    assert estimate(request_for("r", 100)) == 0
    clock.advance(60.0)
    assert model.output_estimator()(request_for("r", 100, wanted_len=100)) == 50


def test_overflowing_output_history_keeps_the_last_learned_estimates(model, request_for):
    for observed in (40, 50, 60):
        model.saw_completion(100, 100, observed)
    model.refresh_output_estimates()
    for n in range(200):
        model.saw_completion(n, 100, 90)

    ratios, _ = model.refresh_output_estimates()

    assert ratios == {(128, 128): 0.5}
    assert model.output_estimator()(request_for("r", 300)) == 0


def test_history_summary_reports_each_window(model):
    model.saw_arrival(100, wanted_len=10)

    summary = model.history_summary()

    assert set(summary) == {
        "unsized",
        "arrivals",
        "expected_decode",
        "observed_decode",
        "residency",
    }
    assert (summary["arrivals"]["observations"], summary["unsized"]["pending"]) == (1, 0)


@pytest.mark.parametrize(("value", "result"), [(1.23456789, 1.234568), (math.inf, None)])
def test_rounded_rounds_finite_values_and_drops_the_rest(value, result):
    assert rounded(value) == result


def test_repricing_reuses_decode_capacities(model, clock, monkeypatch):
    for n in range(20):
        model.saw_arrival(100 + 37 * n, wanted_len=50 + 11 * n)
    calls = []
    decode_rps = Profile.decode_rps

    def counted(self, *args, **kwargs):
        calls.append(self.iid)
        return decode_rps(self, *args, **kwargs)

    monkeypatch.setattr(Profile, "decode_rps", counted)
    _, first = price(model, clock)
    priced = len(calls)
    decode_only = (model.scheduler.profiles.get("d2"),)
    model.price_profiles(clock(), window_s=60.0, step_s=1.0, profiles=decode_only)
    both = len(calls)
    _, again = price(model, clock, horizon_s=30.0)
    model.price_profiles(clock(), window_s=60.0, step_s=1.0, profiles=decode_only)

    assert 0 < priced < both
    assert len(calls) == both
    assert again == pytest.approx(first)


@pytest.mark.parametrize(
    ("slope", "correction", "tpot_s"),
    [
        pytest.param(1e-5, 1.0, 0.05, id="refit-profile"),
        pytest.param(None, 1.5, 0.05, id="other-correction"),
        pytest.param(None, 1.0, 0.03, id="other-tpot"),
    ],
)
def test_repricing_matches_a_fresh_model(model, clock, make_profile, slope, correction, tpot_s):
    fresh = DemandModel(model.monitor, model.scheduler, clock, window_s=60.0, bucket_s=1.0)
    fresh.started_at = model.started_at
    for each in (model, fresh):
        for _ in range(20):
            each.saw_arrival(1000, wanted_len=200)
    base = (make_profile("d0", tpot_slope=1e-6),)
    other = base if slope is None else (make_profile("d0", tpot_slope=slope),)

    def decode(each, profiles, scale):
        return each.price_profiles(
            clock(), window_s=60.0, step_s=1.0, profiles=profiles, correction=scale
        ).decode_engines

    before = decode(model, base, 1.0)
    model.scheduler.slo = SLO(ttft_s=1.0, tpot_s=tpot_s)
    after = decode(model, other, correction)

    assert after == pytest.approx(decode(fresh, other, correction))
    assert after > before


def test_pricing_without_profiles_reads_no_decode_rows(model, clock, monkeypatch, request_for):
    model.saw_completion(1000, 100, 90, at=clock() - 100.0)
    model.saw_arrival(1000, wanted_len=100)
    model.sample()
    clock.advance(30.0)
    model.saw_arrival(1000, wanted_len=100)
    model.saw_completion(1000, 100, 80)
    model.unsized_pending = 1
    model.monitor.dispatched("d2", request_for("r0", 20_000, "decode"))
    model.sample()

    def unexpected(*_args, **_kwargs):
        raise AssertionError("read decode rows without profiles")

    monkeypatch.setattr(model.expected_decode, "rows", unexpected)
    demand = model.price_profiles(
        clock(), window_s=60.0, step_s=1.0, profiles=(), horizon_s=10.0, resident_s=5.0
    )

    assert demand == Demand(
        prefill_engines=0.0,
        decode_engines=pytest.approx(0.5),
        arrivals=3,
        output_observations=2,
        complete=False,
        arrivals_beyond_profile=0,
        unsized_offers=1,
    )


def test_pricing_without_profiles_learns_output_estimates(model, clock):
    for observed in (40, 50, 60):
        model.saw_completion(100, 100, observed)

    demand = model.price_profiles(clock(), window_s=60.0, step_s=1.0, profiles=())
    # Exceeding 128 shapes in a bucket triggers overflow, forcing refresh_output_estimates() to
    # fall back to the estimates learned during the earlier price_profiles() call.
    for n in range(200):
        model.saw_completion(100 + n, 100, 50)

    assert demand.complete is False
    assert model.refresh_output_estimates()[0] == {(128, 128): 0.5}


def test_pricing_with_each_set_of_output_estimates(model, clock):
    for _ in range(10):
        model.saw_arrival(100, wanted_len=1000)
    requested = model.refresh_output_estimates()
    _, wanted = price(model, clock, estimates=requested)
    for _ in range(10):
        model.saw_completion(100, 1000, 100)
    learned = model.refresh_output_estimates()

    _, shorter = price(model, clock, estimates=learned)
    _, again = price(model, clock, estimates=requested)

    assert 0.0 < shorter < wanted
    assert again == pytest.approx(wanted)
