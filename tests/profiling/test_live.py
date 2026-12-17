"""Tests for a live narwhal-profile sweep against fake engines."""

from __future__ import annotations

import json
import pickle

import httpx
import pytest

from narwhal.contracts import LIFECYCLE, MEMBERSHIP, versioned
from narwhal.profiling.probe import fleet as fleet_probe
from narwhal.profiling.probe import instance as instance_probe
from narwhal.profiling.probe.cli import main
from narwhal.profiling.probe.instance import KeptPrefill
from narwhal.profiling.store import ProfileStore

from .conftest import write_limits

SWEEP = [
    "--prefill-lens",
    "100,400,1600",
    "--decode-input-lens",
    "50,200",
    "--decode-concurrency",
    "1,2",
    "--decode-tokens",
    "8",
    "--decode-repeats",
    "1",
    "--cached-prefix-lens",
    "200,400,800",
    "--cached-suffix-lens",
    "50,150",
]


@pytest.fixture(autouse=True)
def no_tool_metrics(monkeypatch):
    """Environment without a tool metrics URL."""
    monkeypatch.delenv("NARWHAL_TOOL_METRICS_URL", raising=False)


@pytest.fixture
def sweep(fleet_file, timed_engines, routed):
    """Run narwhal-profile with a short sweep on engine e0 of the fake engines."""
    routed(timed_engines.transport)
    fleet = fleet_file()

    def run(*arguments: str) -> int:
        return main(["--fleet", str(fleet), "--only", "e0", *SWEEP, *arguments])

    return run


def evidence(tmp_path) -> dict:
    """Engine evidence in the sample sidecar."""
    return json.loads((tmp_path / "profiles.samples.json").read_text())["engines"]


def test_a_sweep_writes_a_profile_bound_to_the_engine_generation(
    sweep, timed_engines, tmp_path, capsys
):
    timed_engines["e0"].kv_capacity = 100_000

    assert sweep() == 0

    profile = ProfileStore(tmp_path / "profiles.json").get("e0")
    assert (profile.ttft_a, profile.ttft_b, profile.ttft_c) == pytest.approx(
        (1e-8, 1e-4, 0.01), rel=1e-3
    )
    assert profile.tpot_request_slope == pytest.approx(1e-3, rel=0.05)
    assert (profile.prefill_min_tokens, profile.prefill_max_tokens) == (100, 1600)
    assert (profile.decode_min_requests, profile.decode_max_requests) == (1, 2)
    assert profile.kv_capacity_tokens == 100_000
    assert profile.decode_fit_mape < 0.01
    assert profile.generation_digest == timed_engines.digest("e0")
    assert profile.cached_ttft_a is None
    # The fake engine prefills queued prompts one at a time, each with its curve constant.
    assert (profile.ttft_queue_b, profile.ttft_queue_c) == pytest.approx((0.0, 0.01), abs=1e-6)
    queue = evidence(tmp_path)["e0"]["prefill_queue"]
    assert {row[1] for row in queue["samples"]} == {100, 400}
    assert (queue["lengths"], queue["kv_capacity_tokens"]) == ([100, 400], 100_000)
    assert evidence(tmp_path)["e0"]["cached_prefill"]["reason"] == (
        "engine exports no prefix-cache hit counter"
    )
    assert f"wrote 1 profile(s) to {tmp_path / 'profiles.json'}" in capsys.readouterr().out


def test_a_sweep_records_the_seconds_of_each_phase(sweep, tmp_path, capsys):
    assert sweep() == 0

    seconds = evidence(tmp_path)["e0"]["seconds"]
    assert {"prefill", "decode", "fits", "engine"} <= set(seconds)
    assert all(value >= 0 for value in seconds.values())
    assert seconds["engine"] >= sum(value for phase, value in seconds.items() if phase != "engine")
    assert "    seconds: " in capsys.readouterr().out


def test_sweep_skips_bursts_over_kv_cache(sweep, timed_engines, tmp_path):
    # 16 prompts of 400 tokens and their output token need 6,416 KV tokens.
    timed_engines["e0"].kv_capacity = 5000

    assert sweep() == 0

    queue = evidence(tmp_path)["e0"]["prefill_queue"]
    assert queue["lengths"] == [100]
    assert {row[1] for row in queue["samples"]} == {100}


def test_a_sweep_fits_warm_prefill_on_an_engine_with_a_prefix_cache(sweep, timed_engines, tmp_path):
    timed_engines["e0"].prefix_cache = True

    assert sweep("--warmup-requests", "1") == 0

    profile = ProfileStore(tmp_path / "profiles.json").get("e0")
    assert profile.cached_min_prefix_tokens == 201
    assert profile.cached_cv_mape < 0.01
    assert evidence(tmp_path)["e0"]["prefix_cache_hit_tokens"] == 0


def test_a_stall_from_prefill_legs_fits_a_slowdown_of_one(
    fleet_file, timed_engines, routed, tmp_path
):
    routed(timed_engines.transport)
    fleet = fleet_file(serving={"prefill_on_decode": True})

    assert main(["--fleet", str(fleet), "--only", "e0", *SWEEP]) == 0

    profile = ProfileStore(tmp_path / "profiles.json").get("e0")
    assert profile.decode_prefill_slowdown == pytest.approx(1.0, rel=0.01)
    assert 0 < profile.decode_prefill_max_share < 0.5
    assert len(evidence(tmp_path)["e0"]["prefill_share"]["samples"]) == 3


def test_an_unhealthy_engine_stops_the_sweep_with_status_1(sweep, timed_engines, capsys):
    timed_engines["e0"].statuses["/health"] = 503

    assert sweep() == 1
    assert "e0: not healthy, aborting" in capsys.readouterr().err


def test_a_failed_probe_stops_the_sweep_and_records_the_error(
    sweep, timed_engines, tmp_path, capsys
):
    timed_engines["e0"].statuses["/v1/completions"] = 500

    assert sweep() == 1

    assert "prefill probe failed" in evidence(tmp_path)["e0"]["error"]
    assert not (tmp_path / "profiles.json").exists()
    assert "narwhal-profile: profile fleet" in capsys.readouterr().err


def test_a_decode_fit_outside_the_fleet_limits_rejects_the_profile(sweep, timed_engines, tmp_path):
    timed_engines["e0"].interval = lambda streams, resident: 0.01 * streams**3

    assert sweep() == 1
    found = evidence(tmp_path)["e0"]
    assert "profile rejected" in found["error"]
    assert "rejected_measurements" not in found


def test_a_fit_just_over_the_limit_is_measured_three_times_before_it_fails(
    sweep, tmp_path, monkeypatch
):
    monkeypatch.setattr(fleet_probe, "_noise", lambda *args: True)
    monkeypatch.setattr(
        fleet_probe,
        "decode_evidence_problems",
        lambda *args, **kwargs: ["e0 decode_fit_mape 0.0600 exceeds the limit"],
    )

    assert sweep() == 1

    found = evidence(tmp_path)["e0"]
    assert len(found["rejected_measurements"]) == fleet_probe.REJECTED_REMEASUREMENTS


def test_an_engine_whose_decode_fit_is_rejected_is_measured_again(
    sweep, tmp_path, monkeypatch, capsys
):
    answers = iter([["e0 decode_fit_mape 0.0600 exceeds the profile-validation limit 0.05"]])
    monkeypatch.setattr(
        fleet_probe, "decode_evidence_problems", lambda *args, **kwargs: next(answers, [])
    )
    monkeypatch.setattr(fleet_probe, "_noise", lambda *args: True)

    assert sweep() == 0

    assert ProfileStore(tmp_path / "profiles.json").get("e0") is not None
    [rejected] = evidence(tmp_path)["e0"]["rejected_measurements"]
    assert "decode_fit_mape 0.0600" in rejected
    assert "measuring again (1 of 2)" in capsys.readouterr().out


def prefill_requests(engine) -> int:
    """Completion requests of an engine that are not decode or warm-up requests of 8 tokens."""
    paths = [r for r in engine.requests if r.url.path == "/v1/completions"]
    return sum(json.loads(r.content)["max_tokens"] != 8 for r in paths)


def test_a_rejected_engine_measures_only_its_decode_again(
    sweep, timed_engines, tmp_path, monkeypatch
):
    assert sweep("--overwrite") == 0
    once = prefill_requests(timed_engines["e0"])
    timed_engines["e0"].requests.clear()
    answers = iter([["e0 decode_fit_mape 0.0600 exceeds the profile-validation limit 0.05"]])
    monkeypatch.setattr(
        fleet_probe, "decode_evidence_problems", lambda *args, **kwargs: next(answers, [])
    )
    monkeypatch.setattr(fleet_probe, "_noise", lambda *args: True)

    assert sweep("--overwrite") == 0

    assert prefill_requests(timed_engines["e0"]) == once
    found = evidence(tmp_path)["e0"]
    assert found["kept_prefill"] is True
    assert len(found["rejected_measurements"]) == 1


def test_a_context_limit_below_the_sweep_exits_with_status_2(sweep, timed_engines, capsys):
    timed_engines["e0"].max_model_len = 300

    assert sweep() == 2
    assert "max_model_len 300 leaves too few sweep points" in capsys.readouterr().err


def test_a_sweep_refuses_existing_outputs_without_overwrite(sweep, tmp_path, capsys):
    (tmp_path / "profiles.json").write_text("{}")

    assert sweep() == 2
    assert "output exists" in capsys.readouterr().err


def test_overwrite_replaces_the_store_with_the_selected_engines(sweep, tmp_path, write_store):
    write_store()
    (tmp_path / "profiles.samples.json").write_text("{}")

    assert sweep("--overwrite") == 0
    assert len(ProfileStore(tmp_path / "profiles.json")) == 1


def test_a_selection_without_engines_exits_with_status_2(fleet_file, capsys):
    assert main(["--fleet", str(fleet_file()), "--only", "e9"]) == 2
    assert "no matching instances" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("iids", "arguments", "message"),
    [
        (("e0",), [], "needs a peer engine"),
        (("e0", "e1"), ["--only", "e0"], "pass --router-url"),
    ],
    ids=["one-engine", "selection-without-router"],
)
def test_a_role_switching_backend_refuses_an_unsafe_sweep(
    fleet_file, capsys, iids, arguments, message
):
    fleet = fleet_file(*iids, engine={"backend": "sglang"})

    assert main(["--fleet", str(fleet), *arguments]) == 2
    assert message in capsys.readouterr().err


def test_a_sweep_records_the_sequence_limit_it_applied(sweep, tmp_path):
    limits = write_limits(tmp_path, {"e0": 2, "e1": 2})

    assert sweep("--limits", str(limits)) == 0
    assert evidence(tmp_path)["e0"]["max_num_seqs"] == 2


def attest_sequences(monkeypatch, limit: int | None) -> None:
    """Make the sweep read attested launches of e0 and e1, with or without a sequence flag."""
    paired = fleet_probe.paired_transport
    args = [] if limit is None else ["--max-num-seqs", str(limit)]

    async def attested(*arguments, **kwargs):
        pairing, _ = await paired(*arguments, **kwargs)
        return pairing, {"e1": {"args": args}, "e0": {"args": args}}

    monkeypatch.setattr(fleet_probe, "paired_transport", attested)


@pytest.mark.parametrize(
    ("listed", "launched"), [(4, 2), (2, 4), (2, None)], ids=["launch", "file", "unattested"]
)
def test_a_sweep_takes_the_lower_sequence_limit(sweep, tmp_path, monkeypatch, listed, launched):
    limits = write_limits(tmp_path, {"e0": listed, "e1": listed})
    attest_sequences(monkeypatch, launched)
    probe, decoded = instance_probe.probe_decode, []

    async def probe_decode(*args, **kwargs):
        decoded.append(kwargs["max_num_seqs"])
        return await probe(*args, **kwargs)

    monkeypatch.setattr(instance_probe, "probe_decode", probe_decode)

    assert sweep("--limits", str(limits)) == 0
    assert evidence(tmp_path)["e0"]["max_num_seqs"] == 2
    assert decoded == [2]


def test_a_sweep_without_a_limits_file_keeps_its_concurrency(sweep, tmp_path, monkeypatch):
    attest_sequences(monkeypatch, 2)

    assert sweep("--decode-concurrency", "1,2,4") == 0
    assert evidence(tmp_path)["e0"]["sweep"]["decode_concurrency"] == [1, 2, 4]


def test_an_sglang_sweep_refuses_an_engine_the_router_still_serves(
    fleet_file, routed, monkeypatch, capsys
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", "ab" * 32)
    membership = versioned(MEMBERSHIP, {"engines": [{"iid": "e1", "url": "http://127.0.0.1:2"}]})
    lifecycle = versioned(
        LIFECYCLE, {"router": {"controls_fleet": True}, "engines": {"e1": {"state": "active"}}}
    )

    def handle(request):
        if request.headers.get("authorization") != "Bearer " + "ab" * 32:
            return httpx.Response(401)
        document = membership if request.url.path == "/narwhal/engines" else lifecycle
        return httpx.Response(200, json=document)

    routed(httpx.MockTransport(handle))
    fleet = fleet_file(engine={"backend": "sglang"})
    document = json.loads(fleet.read_text())
    for port, engine in enumerate(document["engines"], 1):
        engine["url"] = f"http://127.0.0.1:{port}"
    fleet.write_text(json.dumps(document))
    arguments = ["--only", "e0", "--router-url", "http://router:9000"]

    assert main(["--fleet", str(fleet), *arguments]) == 1
    assert "peer e1 is active" in capsys.readouterr().err


def test_a_sweep_with_a_router_url_needs_the_control_token(fleet_file, monkeypatch, capsys):
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN", raising=False)
    fleet = fleet_file(engine={"backend": "sglang"})

    assert main(["--fleet", str(fleet), "--only", "e0", "--router-url", "http://router:9000"]) == 2
    assert "NARWHAL_ROUTER_TOKEN" in capsys.readouterr().err


def test_an_sglang_sweep_needs_attestation_urls_for_its_pairs(fleet_file, capsys):
    fleet = fleet_file("e0", "e1", "e2", engine={"backend": "sglang"})

    assert main(["--fleet", str(fleet), "--only", "e0", "--no-router"]) == 2
    assert "has no attestation URL" in capsys.readouterr().err


def test_engines_on_dedicated_devices_are_profiled_in_separate_processes(
    fleet_file, timed_engines, routed, monkeypatch
):
    routed(timed_engines.transport)
    split = []

    async def apart(cfg, lanes, *args, **kwargs):
        split.append([[spec.iid for spec in lane] for lane in lanes])
        return 0

    monkeypatch.setattr(fleet_probe, "_run_lanes_apart", apart)

    assert main(["--fleet", str(fleet_file()), *SWEEP]) == 0
    assert split == [[["e0"], ["e1"]]]


def test_a_rejection_crosses_a_process_boundary_whole():
    kept = ("digest", KeptPrefill([(100.0, 0.1)], 16, [], "no cache"))
    rejection = fleet_probe.ProfileRejected("e0 rejected", remeasure=False, kept=kept)

    found = pickle.loads(pickle.dumps(rejection))

    assert (str(found), found.remeasure, found.kept) == ("e0 rejected", False, kept)


def test_an_http_error_of_a_lane_crosses_a_process_boundary(monkeypatch):
    async def run(*_, **__):
        request = httpx.Request("GET", "http://e0:8000/version")
        httpx.Response(503, request=request).raise_for_status()

    monkeypatch.setattr(fleet_probe, "run", run)

    with pytest.raises(httpx.HTTPError) as failure:
        fleet_probe._lane_worker(None, {"e0"}, None, None, None, None, [])
    found = pickle.loads(pickle.dumps(failure.value))

    assert isinstance(found, httpx.HTTPError)
    assert "503 Service Unavailable" in str(found)
    assert "http://e0:8000/version" in str(found)
